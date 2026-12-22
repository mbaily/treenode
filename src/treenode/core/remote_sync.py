"""Centralized HTTPS sync client for desktop/laptop TUI & CLI replicas.

Pure core module (never imports `ui` or `web`). Speaks the exact same
`/api/sync/{full,pull,push}` protocol as the Svelte 5 PWA (`frontend/src/lib/sync.ts`),
using Python stdlib `urllib.request` (zero extra production dependencies) with
an injectable transport for fast deterministic testing and fuzzing.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from treenode import __version__
from treenode.core.store import LIST_LWW_PREFIXES, MAX_CLIENT_CLOCK_AHEAD, Store, _q
from treenode.core.sync import (
    SYNC_TABLES,
    remap_field_default,
    remap_snapshot_payload,
    remap_wikilinks_text,
    replay_target,
)
from treenode.db.schema import SCHEMA_VERSION, TABLE_KEYS, monotonic_utc_now, observe_utc
from treenode.errors import TreenodeError, ValidationError

DEFAULT_TIMEOUT = 15.0

# Table PKs including db_snapshot (not in TABLE_KEYS because it's non-undoable)
_ALL_SYNC_PKS: dict[str, tuple[str, ...]] = {
    **TABLE_KEYS,
    "db_snapshot": ("id",),
}

# Ops whose side effects touch many rows / server-side generated IDs -> force full pull after push
_STRUCTURAL_PREFIXES = (
    "branch.",
    "node_snapshot.",
    "db_snapshot.",
    "node.clone",
    "node.paste_outline",
    "node.import_text",
    "node.sort",
    "tag.rename",
    "field_def.move_to_node",
    "field_def.promote",
    "tx.replay",
)

# Columns that hold entity IDs (negative until mapped by server)
_TEMP_ID_COLUMNS: dict[str, tuple[str, ...]] = {
    "type": ("id", "parent_id", "child_type_id"),
    "type_default_tag": ("type_id",),
    "node": ("id", "parent_id", "orig_parent_id", "type_id", "branch_id"),
    "node_tag": ("node_id",),
    "field_def": ("id", "owner_id", "overrides_def_id"),
    "field_value": ("node_id", "field_def_id"),
    "bookmark": ("id", "node_id"),
    "saved_search": ("id",),
    "voice_readout": ("id",),
    "planner_profile": ("id",),
    "planner_context": ("id", "profile_id"),
    "node_branch": ("id", "node_id", "stash_node_id", "base_snapshot_id"),
    "node_snapshot": ("id", "node_id"),
    "db_snapshot": ("id",),
}

_NEG_HASH_RE = re.compile(r"^#(-\d+)$")


class SyncError(TreenodeError):
    """Base error for remote sync failures."""


class SyncOfflineError(SyncError):
    """Network unreachable, connection refused, DNS failure, or timeout."""


class SyncAuthError(SyncError):
    """Remote server rejected credentials (HTTP 401/403)."""


class SyncServerError(SyncError):
    """Remote server returned an unexpected error (400/404/500/503)."""


class SyncReadOnlyError(SyncServerError):
    """The server rejected a write. Keep the entire local queue intact."""

    def __init__(self) -> None:
        super().__init__("remote database is read-only — pending edits kept locally until writable")


class SyncNotFoundError(SyncServerError):
    """Remote endpoint returned HTTP 404."""


# (method, url, headers, body, timeout) -> (status_code, response_bytes)
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]


@dataclass
class SyncResult:
    pushed: int = 0
    pulled_changes: int = 0
    pulled_full: bool = False
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    remapped: dict[str, dict[str, int]] = field(default_factory=dict)
    seq: int = 0
    changed: bool = False
    pending: int = 0
    readonly: bool = False


@dataclass(frozen=True, slots=True)
class RemoteMount:
    name: str
    readonly: bool


# =============================================================================
# URL normalization & credentials store (~/.config/treenode/remotes.json, 0600)
# =============================================================================

def remotes_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "treenode" / "remotes.json"


def normalize_remote_url(raw_url: str) -> tuple[str, str | None, str | None]:
    """Validate and normalize a remote DB mount URL.
    Strips trailing slash and any embedded `user:pass@` (returned separately
    so credentials are never persisted inside `.db` files)."""
    s = raw_url.strip()
    if not s:
        raise ValidationError("remote URL cannot be empty")
    parts = urllib.parse.urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValidationError(f"invalid remote URL (expected http:// or https://): {raw_url!r}")
    username = urllib.parse.unquote(parts.username) if parts.username is not None else None
    password = urllib.parse.unquote(parts.password) if parts.password is not None else None
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path.rstrip("/")
    clean = urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, "", ""))
    return clean, username, password


def url_origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return f"{parts.scheme.lower()}://{netloc}"


def default_local_filename(url: str) -> str:
    """Derive `<name>.db` from a remote mount URL (e.g. `.../my_lists` -> `my_lists.db`)."""
    parts = urllib.parse.urlsplit(url)
    seg = [p for p in parts.path.split("/") if p]
    name = seg[-1] if seg else (parts.hostname or "treenode")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "treenode"
    return name if name.endswith(".db") else f"{name}.db"


def _read_remotes_file(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            out: dict[str, dict[str, str]] = {}
            for k, v in data.items():
                if not isinstance(v, dict):
                    continue
                clean_v = {str(ek): str(ev) for ek, ev in v.items() if isinstance(ev, str)}
                if clean_v:
                    out[str(k)] = clean_v
            return out
    except (ValueError, OSError):
        pass
    return {}


def _match_remote_entry(url: str, *, path: Path | None = None) -> dict[str, str] | None:
    clean, _, _ = normalize_remote_url(url)
    p = path or remotes_path()
    entries = _read_remotes_file(p)
    if not entries:
        return None
    origin = url_origin(clean)
    best_key = ""
    best_val: dict[str, str] | None = None
    for key, val in entries.items():
        k = key.rstrip("/")
        if clean == k or clean.startswith(k + "/") or origin == k:
            if len(k) > len(best_key):
                best_key = k
                best_val = val
    return best_val


def load_auth(url: str, *, path: Path | None = None) -> tuple[str, str] | None:
    """Look up Basic Auth credentials for `url`:
    1. `TREENODE_SYNC_USER` (+ `TREENODE_SYNC_PASSWORD`) env vars;
    2. `~/.config/treenode/remotes.json` (longest matching URL prefix / origin)."""
    env_user = os.environ.get("TREENODE_SYNC_USER")
    if env_user is not None and env_user != "":
        return env_user, os.environ.get("TREENODE_SYNC_PASSWORD", "")
    _, emb_u, emb_p = normalize_remote_url(url)
    if emb_u is not None:
        return emb_u, emb_p or ""
    best_val = _match_remote_entry(url, path=path)
    if best_val is not None and "username" in best_val and "password" in best_val:
        return best_val["username"], best_val["password"]
    return None


def load_ca_cert(url: str, *, path: Path | None = None) -> str | None:
    """Look up a custom CA certificate bundle path for `url`:
    1. `TREENODE_SYNC_CA_CERT` env var;
    2. `~/.config/treenode/remotes.json` entry's `ca_cert`;
    3. `SSL_CERT_FILE` env var."""
    env_ca = os.environ.get("TREENODE_SYNC_CA_CERT", "").strip()
    if env_ca:
        return env_ca
    entry = _match_remote_entry(url, path=path)
    if entry and entry.get("ca_cert"):
        return entry["ca_cert"]
    ssl_env = os.environ.get("SSL_CERT_FILE", "").strip()
    if ssl_env:
        return ssl_env
    return None


def save_auth(
    url: str,
    username: str | None = None,
    password: str | None = None,
    *,
    ca_cert: str | Path | None = None,
    path: Path | None = None,
    by_origin: bool = True,
) -> Path:
    """Persist Basic Auth credentials and/or custom `ca_cert` path to `remotes.json`
    with strict `0600` permissions."""
    clean, _, _ = normalize_remote_url(url)
    key = url_origin(clean) if by_origin else clean
    p = path or remotes_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    entries = _read_remotes_file(p)
    cur = dict(entries.get(key, {}))
    if username is not None:
        cur["username"] = username
        cur["password"] = password or ""
    if ca_cert is not None and str(ca_cert).strip():
        cur["ca_cert"] = str(Path(ca_cert).expanduser().resolve())
    entries[key] = cur
    raw = json.dumps(entries, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".remotes-", suffix=".tmp", dir=str(p.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return p


def build_ssl_context(ca_cert: str | Path | None) -> ssl.SSLContext | None:
    """Build a verifying TLS context for a custom/homelab CA certificate.
    Clears `VERIFY_X509_STRICT` (Python 3.13+ default) so self-signed root CAs
    without an explicit `keyUsage` extension verify cleanly while keeping full
    certificate chain and hostname verification enabled."""
    if ca_cert is None or not str(ca_cert).strip():
        return None
    p = Path(ca_cert).expanduser()
    if not p.is_file():
        raise SyncError(f"CA certificate file not found: {p}")
    try:
        ctx = ssl.create_default_context(cafile=str(p))
    except (ssl.SSLError, OSError) as e:
        raise SyncError(f"could not load CA certificate {p}: {e}") from e
    strict_flag = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict_flag:
        ctx.verify_flags &= ~strict_flag
    return ctx


# =============================================================================
# HTTP transport
# =============================================================================

def _make_urllib_transport(ca_cert: str | Path | None = None) -> Transport:
    ctx = build_ssl_context(ca_cert)

    def _run(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except OSError:
                data = b""
            return int(e.code), data
        except ssl.SSLError as e:
            raise SyncError(f"TLS error: {e}") from e
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, ssl.SSLError):
                raise SyncError(f"TLS error: {reason}") from e
            raise SyncOfflineError(f"offline: {reason}") from e
        except (TimeoutError, OSError) as e:
            raise SyncOfflineError(f"offline: {e}") from e

    return _run


def urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    return _make_urllib_transport(None)(method, url, headers, body, timeout)


def _http_json(
    method: str,
    url: str,
    *,
    auth: tuple[str, str] | None = None,
    ca_cert: str | Path | None = None,
    body_obj: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": f"treenode/{__version__}",
        "X-Treenode-Schema": str(SCHEMA_VERSION),
    }
    body: bytes | None = None
    if method == "POST":
        headers["Content-Type"] = "application/json"
        headers["X-Requested-With"] = "treenode"
        body = json.dumps(body_obj or {}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if auth is not None:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    fn = transport or _make_urllib_transport(ca_cert)
    status, raw = fn(method, url, headers, body, timeout)

    parsed: dict[str, Any] | None = None
    if raw:
        try:
            obj = json.loads(raw.decode("utf-8-sig"))
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None

    if status == 401:
        raise SyncAuthError("authentication required (HTTP 401)")
    if status == 403:
        err = (parsed or {}).get("error") or ""
        if "read-only" in err.lower() or "readonly" in err.lower():
            raise SyncReadOnlyError()
        raise SyncAuthError(f"access forbidden (HTTP 403){': ' + err if err else ''}")
    if status in (404, 503):
        err = (parsed or {}).get("error") or "database not found or unmounted"
        error = SyncNotFoundError if status == 404 else SyncServerError
        raise error(f"{err} (HTTP {status})")
    if status >= 400:
        err = (parsed or {}).get("error") or raw.decode("utf-8", errors="replace")[:200]
        raise SyncServerError(f"sync request failed (HTTP {status}): {err}")
    if parsed is None:
        raise SyncServerError("server returned invalid JSON")
    return parsed


# =============================================================================
# Local SQLite remapping, snapshot loading & delta application
# =============================================================================

def _map_id(mapping: dict[str, int] | None, val: Any) -> Any:
    if val is None or not mapping:
        return val
    mapped = mapping.get(str(val))
    return mapped if mapped is not None else val


def _remap_outbox_payload(
    op_type: str, payload: dict[str, Any], id_map: dict[str, dict[str, int]],
    def_kinds: dict[int, str],
) -> dict[str, Any]:
    """Remap temp IDs inside a pending outbox op payload (matches `frontend/src/lib/lww.ts:remapOutbox`)."""
    nmap = id_map.get("node")
    tmap = id_map.get("type")
    fmap = id_map.get("field_def")
    bmap = id_map.get("bookmark")
    ppmap = id_map.get("planner_profile")
    pcmap = id_map.get("planner_context")
    brmap = id_map.get("node_branch")
    nsmap = id_map.get("node_snapshot")
    dsmap = id_map.get("db_snapshot")

    def mlist(m: dict[str, int] | None, vals: Any) -> Any:
        if not isinstance(vals, list) or not m:
            return vals
        return [_map_id(m, v) for v in vals]

    p = dict(payload)
    if "node_id" in p:
        p["node_id"] = _map_id(nmap, p["node_id"])
    if "src_node_id" in p:
        p["src_node_id"] = _map_id(nmap, p["src_node_id"])
    if "dst_node_id" in p:
        p["dst_node_id"] = _map_id(nmap, p["dst_node_id"])
    if "target_id" in p:
        p["target_id"] = _map_id(nmap, p["target_id"])
    if "carry_from_id" in p:
        p["carry_from_id"] = _map_id(nmap, p["carry_from_id"])
    if "parent_id" in p:
        p["parent_id"] = _map_id(tmap if op_type.startswith("type.") else nmap, p["parent_id"])
    if "ids" in p:
        p["ids"] = mlist(nmap, p["ids"])
    if "parent_ids" in p:
        p["parent_ids"] = mlist(nmap, p["parent_ids"])
    if "before_ids" in p:
        p["before_ids"] = mlist(nmap, p["before_ids"])
    if "before_id" in p:
        p["before_id"] = _map_id(nmap, p["before_id"])
    if "next_id" in p:
        # The entry this one was placed before, in a list of the same kind.
        p["next_id"] = _map_id(id_map.get(op_type.split(".")[0]), p["next_id"])
    # Keep the original target of a queued edit. Only its temporary ID
    # tells the server whether this create merged into another writer's row.
    # References (a node's type, a context's profile, etc.) still remap.
    # That goes for saved searches, readouts and planner contexts too.
    if "type_id" in p and not op_type.startswith("type."):
        p["type_id"] = _map_id(tmap, p["type_id"])
    if "child_type_id" in p:
        p["child_type_id"] = _map_id(tmap, p["child_type_id"])
    if "def_id" in p:
        p["def_id"] = _map_id(fmap, p["def_id"])
    if "def_ids" in p:
        p["def_ids"] = mlist(fmap, p["def_ids"])
    if "base_def_id" in p:
        p["base_def_id"] = _map_id(fmap, p["base_def_id"])
    if "adhoc_def_id" in p:
        p["adhoc_def_id"] = _map_id(fmap, p["adhoc_def_id"])
    if "owner_id" in p:
        p["owner_id"] = _map_id(tmap if p.get("owner_kind") == "type" else nmap, p["owner_id"])
    if "bookmark_id" in p:
        p["bookmark_id"] = _map_id(bmap, p["bookmark_id"])
    if "profile_id" in p and not op_type.startswith("planner_profile."):
        p["profile_id"] = _map_id(ppmap, p["profile_id"])
    if op_type == "planner_state.set_session" and isinstance(p.get("session"), dict) and (nmap or pcmap):
        from treenode.core.planner import remap_planner_session_dict

        p["session"] = remap_planner_session_dict(
            p["session"],
            {int(k): v for k, v in (nmap or {}).items()},
            {int(k): v for k, v in (pcmap or {}).items()},
        )
    if "branch_id" in p:
        p["branch_id"] = _map_id(brmap, p["branch_id"])
    if "from_snapshot_id" in p:
        p["from_snapshot_id"] = _map_id(nsmap, p["from_snapshot_id"])
    if "snapshot_id" in p:
        p["snapshot_id"] = _map_id(dsmap if op_type.startswith("db_snapshot.") else nsmap, p["snapshot_id"])

    if op_type == "node.edit_subtree" and (nmap or tmap):
        renames = p.get("renames")
        if isinstance(renames, dict) and nmap:
            p["renames"] = {str(_map_id(nmap, k)): v for k, v in renames.items()}
        notes_map = p.get("notes")
        if isinstance(notes_map, dict) and nmap:
            p["notes"] = {
                str(_map_id(nmap, k)): remap_wikilinks_text(v, nmap) if isinstance(v, str) else v
                for k, v in notes_map.items()
            }
        creates = p.get("creates")
        if isinstance(creates, list):
            new_creates = []
            for c in creates:
                if isinstance(c, dict):
                    cc = dict(c)
                    if nmap:
                        cc["parent_id"] = _map_id(nmap, cc.get("parent_id"))
                        cc["after_id"] = _map_id(nmap, cc.get("after_id"))
                        if isinstance(cc.get("notes"), str):
                            cc["notes"] = remap_wikilinks_text(cc["notes"], nmap)
                    if tmap:
                        cc["type_id"] = _map_id(tmap, cc.get("type_id"))
                    new_creates.append(cc)
            p["creates"] = new_creates

    if op_type == "tx.replay" and isinstance(p.get("ops"), list):
        p["ops"] = [_remap_undo_op_dict(o, id_map, def_kinds) for o in p["ops"]]

    if isinstance(p.get("notes"), str) and nmap:
        p["notes"] = remap_wikilinks_text(p["notes"], nmap)

    if op_type.startswith("field_def.") and nmap and isinstance(p.get("default_value"), str):
        kind = p.get("kind") or p.get("default_kind") or def_kinds.get(p.get("base_def_id", p.get("def_id")))
        p["default_value"] = remap_field_default(kind, p["default_value"], nmap)

    if op_type in ("field_value.set", "field_def.add", "field_def.bulk_add") and nmap:
        kind = p.get("kind")
        if op_type == "field_value.set":
            kind = p.get("value_kind") or def_kinds.get(p.get("def_id"))
        value = p.get("value")
        if value is not None:
            if kind == "node_link":
                m = _NEG_HASH_RE.fullmatch(str(value).strip())
                if m and m[1] in nmap:
                    p["value"] = f"#{nmap[m[1]]}"
                else:
                    p["value"] = _map_id(nmap, value)
            elif kind == "text" and isinstance(value, str):
                p["value"] = remap_wikilinks_text(value, nmap)
        if op_type == "field_def.bulk_add" and isinstance(p.get("temp_ids"), dict):
            p["temp_ids"] = {str(_map_id(nmap, k)): v for k, v in p["temp_ids"].items()}

    return p


def _remap_row_dict(
    table: str,
    d: dict[str, Any],
    id_map: dict[str, dict[str, int]],
    def_kinds: dict[int, str],
) -> dict[str, Any]:
    out = dict(d)
    nmap = id_map.get("node")
    tmap = id_map.get("type")
    fmap = id_map.get("field_def")
    bmap = id_map.get("bookmark")
    smap = id_map.get("saved_search")
    vmap = id_map.get("voice_readout")
    ppmap = id_map.get("planner_profile")
    pcmap = id_map.get("planner_context")
    brmap = id_map.get("node_branch")
    nsmap = id_map.get("node_snapshot")
    dsmap = id_map.get("db_snapshot")

    if table == "type":
        for col in ("id", "parent_id", "child_type_id"):
            if col in out:
                out[col] = _map_id(tmap, out[col])
    elif table == "type_default_tag":
        if "type_id" in out:
            out["type_id"] = _map_id(tmap, out["type_id"])
    elif table == "node":
        for col in ("id", "parent_id", "orig_parent_id"):
            if col in out:
                out[col] = _map_id(nmap, out[col])
        if "type_id" in out:
            out["type_id"] = _map_id(tmap, out["type_id"])
        if "branch_id" in out:
            out["branch_id"] = _map_id(brmap, out["branch_id"])
        if isinstance(out.get("notes"), str) and nmap:
            out["notes"] = remap_wikilinks_text(out["notes"], nmap)
    elif table == "node_tag":
        if "node_id" in out:
            out["node_id"] = _map_id(nmap, out["node_id"])
    elif table == "field_def":
        for col in ("id", "overrides_def_id"):
            if col in out:
                out[col] = _map_id(fmap, out[col])
        if nmap and isinstance(out.get("default_value"), str):
            kind = out.get("kind") or def_kinds.get(out.get("id"))
            out["default_value"] = remap_field_default(kind, out["default_value"], nmap)
        if "owner_id" in out:
            out["owner_id"] = _map_id(tmap if out.get("owner_kind") == "type" else nmap, out["owner_id"])
    elif table == "field_value":
        if "node_id" in out:
            out["node_id"] = _map_id(nmap, out["node_id"])
        if "field_def_id" in out:
            out["field_def_id"] = _map_id(fmap, out["field_def_id"])
        did = out.get("field_def_id")
        fkind = def_kinds.get(did) if isinstance(did, int) else None
        if fkind == "node_link" and isinstance(out.get("value_text"), str) and out.get("value_num", True) is not None and nmap:
            mapped = nmap.get(out["value_text"])
            if mapped is not None:
                out["value_text"] = str(mapped)
                out["value_num"] = mapped
        elif fkind == "text" and isinstance(out.get("value_text"), str) and nmap:
            out["value_text"] = remap_wikilinks_text(out["value_text"], nmap)
    elif table == "bookmark":
        if "id" in out:
            out["id"] = _map_id(bmap, out["id"])
        if "node_id" in out:
            out["node_id"] = _map_id(nmap, out["node_id"])
    elif table == "saved_search":
        if "id" in out:
            out["id"] = _map_id(smap, out["id"])
    elif table == "voice_readout":
        if "id" in out:
            out["id"] = _map_id(vmap, out["id"])
    elif table == "planner_profile":
        if "id" in out:
            out["id"] = _map_id(ppmap, out["id"])
    elif table == "planner_context":
        if "id" in out:
            out["id"] = _map_id(pcmap, out["id"])
        if "profile_id" in out:
            out["profile_id"] = _map_id(ppmap, out["profile_id"])
    elif table == "planner_state":
        from treenode.core.planner import remap_planner_session_dict, remap_planner_state_key

        if isinstance(out.get("key"), str) and ppmap:
            out["key"] = remap_planner_state_key(out["key"], {int(k): v for k, v in ppmap.items()})
        skey = out.get("key")
        if isinstance(skey, str) and (skey == "session" or skey.startswith("session:")) and isinstance(out.get("value_json"), str) and (nmap or pcmap):
            try:
                parsed = json.loads(out["value_json"])
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                remapped = remap_planner_session_dict(
                    parsed,
                    {int(k): v for k, v in (nmap or {}).items()},
                    {int(k): v for k, v in (pcmap or {}).items()},
                )
                out["value_json"] = json.dumps(remapped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    elif table == "node_branch":
        if "id" in out:
            out["id"] = _map_id(brmap, out["id"])
        for col in ("node_id", "stash_node_id"):
            if col in out:
                out[col] = _map_id(nmap, out[col])
        if "base_snapshot_id" in out:
            out["base_snapshot_id"] = _map_id(nsmap, out["base_snapshot_id"])
    elif table == "node_snapshot":
        if "id" in out:
            out["id"] = _map_id(nsmap, out["id"])
        if "node_id" in out:
            out["node_id"] = _map_id(nmap, out["node_id"])
        if isinstance(out.get("payload"), str) and (nmap or tmap):
            out["payload"] = remap_snapshot_payload(out["payload"], nmap, tmap)
    elif table == "db_snapshot":
        if "id" in out:
            out["id"] = _map_id(dsmap, out["id"])
    return out


def _remap_undo_op_dict(
    op: dict[str, Any],
    id_map: dict[str, dict[str, int]],
    def_kinds: dict[int, str] | None = None,
) -> dict[str, Any]:
    dk = def_kinds if def_kinds is not None else {}
    t = op["t"]
    kind = op["op"]
    if kind == "u":
        # Patches omit primary keys, but field kinds and Planner state
        # decoding depend on them. Keep the original sparse patch shape.
        def patch(data: dict) -> dict:
            mapped = _remap_row_dict(t, op["pk"] | data, id_map, dk)
            return {k: mapped[k] for k in data}

        return {"t": t, "op": "u", "pk": patch(op["pk"]),
                "old": patch(op["old"]), "new": patch(op["new"])}
    return {"t": t, "op": kind, "row": _remap_row_dict(t, op["row"], id_map, dk)}


_LIST_KEY_KINDS = {prefix: kind for kind, prefix in LIST_LWW_PREFIXES.items()}


def _remap_lww_key(key: str, id_map: dict[str, dict[str, int]]) -> str:
    parts = key.split(":")
    if not parts:
        return key
    pfx = parts[0]
    if pfx == "node" and len(parts) >= 3:
        m = _map_id(id_map.get("node"), parts[1])
        return f"node:{m}:{':'.join(parts[2:])}"
    if pfx == "fv" and len(parts) == 3:
        mn = _map_id(id_map.get("node"), parts[1])
        mf = _map_id(id_map.get("field_def"), parts[2])
        return f"fv:{mn}:{mf}"
    if pfx == "ntag" and len(parts) >= 3:
        m = _map_id(id_map.get("node"), parts[1])
        return f"ntag:{m}:{':'.join(parts[2:])}"
    if pfx == "type" and len(parts) >= 3:
        m = _map_id(id_map.get("type"), parts[1])
        return f"type:{m}:{':'.join(parts[2:])}"
    if pfx == "ttag" and len(parts) >= 3:
        m = _map_id(id_map.get("type"), parts[1])
        return f"ttag:{m}:{':'.join(parts[2:])}"
    if pfx == "fdef" and len(parts) == 2:
        m = _map_id(id_map.get("field_def"), parts[1])
        return f"fdef:{m}"
    if (kind := _LIST_KEY_KINDS.get(pfx)) and len(parts) >= 2:
        m = _map_id(id_map.get(kind), parts[1])
        return ":".join([pfx, str(m), *parts[2:]])
    if pfx == "pp" and len(parts) == 2:
        m = _map_id(id_map.get("planner_profile"), parts[1])
        return f"pp:{m}"
    if pfx == "br" and len(parts) == 2:
        m = _map_id(id_map.get("node_branch"), parts[1])
        return f"br:{m}"
    if pfx == "ps" and len(parts) >= 2 and id_map.get("planner_profile"):
        from treenode.core.planner import remap_planner_state_key

        rest = ":".join(parts[1:])
        return f"ps:{remap_planner_state_key(rest, {int(k): v for k, v in id_map['planner_profile'].items()})}"
    return key


def _remap_local_sqlite(
    conn: sqlite3.Connection, id_map: dict[str, dict[str, int]], merged: set[tuple[str, str]],
) -> bool:
    """Apply `id_map` across all local SQLite tables, outbox, undo log, and LWW keys.
    Must be called inside an active transaction with `PRAGMA defer_foreign_keys = ON`.
    Returns True if any dedup collision occurred (caller should follow with a full pull)."""
    if not any(id_map.values()):
        return False

    had_collision = False
    nmap = {int(k): int(v) for k, v in (id_map.get("node") or {}).items()}
    tmap = {int(k): int(v) for k, v in (id_map.get("type") or {}).items()}
    fmap = {int(k): int(v) for k, v in (id_map.get("field_def") or {}).items()}
    bmap = {int(k): int(v) for k, v in (id_map.get("bookmark") or {}).items()}
    smap = {int(k): int(v) for k, v in (id_map.get("saved_search") or {}).items()}
    vmap = {int(k): int(v) for k, v in (id_map.get("voice_readout") or {}).items()}
    ppmap = {int(k): int(v) for k, v in (id_map.get("planner_profile") or {}).items()}
    pcmap = {int(k): int(v) for k, v in (id_map.get("planner_context") or {}).items()}
    brmap = {int(k): int(v) for k, v in (id_map.get("node_branch") or {}).items()}
    nsmap = {int(k): int(v) for k, v in (id_map.get("node_snapshot") or {}).items()}
    dsmap = {int(k): int(v) for k, v in (id_map.get("db_snapshot") or {}).items()}

    # Snapshot field_def kinds before remapping so we know node_link / text fields
    # (also scan undo_op so deleted field_defs still remap accurately in undo history).
    def_kinds: dict[int, str] = {}
    for r in conn.execute("SELECT id, kind FROM field_def"):
        def_kinds[r["id"]] = r["kind"]
        if r["id"] in fmap:
            def_kinds[fmap[r["id"]]] = r["kind"]
    for r in conn.execute("SELECT op FROM undo_op WHERE op LIKE '%\"field_def\"%'"):
        try:
            uop = json.loads(r["op"])
        except (TypeError, ValueError):
            continue
        if uop.get("t") != "field_def":
            continue
        if uop.get("op") in ("i", "d") and isinstance(uop.get("row"), dict):
            fid = uop["row"].get("id")
            fkind = uop["row"].get("kind")
            if isinstance(fid, int) and isinstance(fkind, str):
                def_kinds.setdefault(fid, fkind)
                if fid in fmap:
                    def_kinds.setdefault(fmap[fid], fkind)
        elif uop.get("op") == "u" and isinstance(uop.get("pk"), dict):
            fid = uop["pk"].get("id")
            for side in ("new", "old"):
                fkind = (uop.get(side) or {}).get("kind")
                if isinstance(fid, int) and isinstance(fkind, str):
                    def_kinds.setdefault(fid, fkind)
                    if fid in fmap:
                        def_kinds.setdefault(fmap[fid], fkind)

    # 1. Types
    for old, new in tmap.items():
        if conn.execute("SELECT 1 FROM type WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("UPDATE type SET parent_id = ? WHERE parent_id = ?", (new, old))
            conn.execute("UPDATE type SET child_type_id = ? WHERE child_type_id = ?", (new, old))
            conn.execute("UPDATE node SET type_id = ? WHERE type_id = ?", (new, old))
            conn.execute(
                "UPDATE field_def SET owner_id = ? WHERE owner_kind = 'type' AND owner_id = ?",
                (new, old),
            )
            conn.execute("DELETE FROM type_default_tag WHERE type_id = ?", (old,))
            conn.execute("DELETE FROM type WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE type SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE type SET parent_id = ? WHERE parent_id = ?", (new, old))
            conn.execute("UPDATE type SET child_type_id = ? WHERE child_type_id = ?", (new, old))
            conn.execute("UPDATE type_default_tag SET type_id = ? WHERE type_id = ?", (new, old))
            conn.execute("UPDATE node SET type_id = ? WHERE type_id = ?", (new, old))
            conn.execute(
                "UPDATE field_def SET owner_id = ? WHERE owner_kind = 'type' AND owner_id = ?",
                (new, old),
            )

    # 2. Nodes
    for old, new in nmap.items():
        if conn.execute("SELECT 1 FROM node WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("UPDATE node SET parent_id = ? WHERE parent_id = ?", (new, old))
            conn.execute("UPDATE node SET orig_parent_id = ? WHERE orig_parent_id = ?", (new, old))
            conn.execute("DELETE FROM node_tag WHERE node_id = ?", (old,))
            conn.execute("DELETE FROM field_value WHERE node_id = ?", (old,))
            conn.execute("DELETE FROM field_def WHERE owner_kind = 'node' AND owner_id = ?", (old,))
            conn.execute("UPDATE bookmark SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute(
                "DELETE FROM node_branch WHERE node_id = ? "
                "AND EXISTS (SELECT 1 FROM node_branch nb2 "
                "WHERE nb2.node_id = ? AND nb2.name = node_branch.name COLLATE NOCASE)",
                (old, new),
            )
            conn.execute("UPDATE node_branch SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute("UPDATE node_branch SET stash_node_id = ? WHERE stash_node_id = ?", (new, old))
            conn.execute("UPDATE node_snapshot SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute("DELETE FROM node WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE node SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE node SET parent_id = ? WHERE parent_id = ?", (new, old))
            conn.execute("UPDATE node SET orig_parent_id = ? WHERE orig_parent_id = ?", (new, old))
            conn.execute("UPDATE node_tag SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute("UPDATE field_value SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute(
                "UPDATE field_def SET owner_id = ? WHERE owner_kind = 'node' AND owner_id = ?",
                (new, old),
            )
            conn.execute("UPDATE bookmark SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute(
                "DELETE FROM node_branch WHERE node_id = ? "
                "AND EXISTS (SELECT 1 FROM node_branch nb2 "
                "WHERE nb2.node_id = ? AND nb2.name = node_branch.name COLLATE NOCASE)",
                (old, new),
            )
            conn.execute("UPDATE node_branch SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute("UPDATE node_branch SET stash_node_id = ? WHERE stash_node_id = ?", (new, old))
            conn.execute("UPDATE node_snapshot SET node_id = ? WHERE node_id = ?", (new, old))
            conn.execute(
                "UPDATE OR IGNORE event_log_node SET node_id = ? WHERE node_id = ?", (new, old)
            )
            conn.execute("DELETE FROM event_log_node WHERE node_id = ?", (old,))

    # 3. Field defs
    for old, new in fmap.items():
        if conn.execute("SELECT 1 FROM field_def WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("UPDATE field_def SET overrides_def_id = ? WHERE overrides_def_id = ?", (new, old))
            conn.execute("UPDATE OR IGNORE field_value SET field_def_id = ? WHERE field_def_id = ?", (new, old))
            conn.execute("DELETE FROM field_value WHERE field_def_id = ?", (old,))
            conn.execute("DELETE FROM field_def WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE field_def SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE field_def SET overrides_def_id = ? WHERE overrides_def_id = ?", (new, old))
            conn.execute("UPDATE field_value SET field_def_id = ? WHERE field_def_id = ?", (new, old))

    # 4. Bookmarks, saved searches, branches, snapshots
    for old, new in bmap.items():
        if conn.execute("SELECT 1 FROM bookmark WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("DELETE FROM bookmark WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE bookmark SET id = ? WHERE id = ?", (new, old))

    for old, new in smap.items():
        if conn.execute("SELECT 1 FROM saved_search WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("DELETE FROM saved_search WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE saved_search SET id = ? WHERE id = ?", (new, old))

    for old, new in vmap.items():
        if conn.execute("SELECT 1 FROM voice_readout WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("DELETE FROM voice_readout WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE voice_readout SET id = ? WHERE id = ?", (new, old))

    for old, new in ppmap.items():
        if conn.execute("SELECT 1 FROM planner_profile WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute(
                "DELETE FROM planner_context WHERE profile_id = ? "
                "AND EXISTS (SELECT 1 FROM planner_context pc2 "
                "WHERE pc2.profile_id = ? AND pc2.name = planner_context.name COLLATE NOCASE)",
                (old, new),
            )
            conn.execute("UPDATE planner_context SET profile_id = ? WHERE profile_id = ?", (new, old))
            conn.execute("DELETE FROM planner_profile WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE planner_profile SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE planner_context SET profile_id = ? WHERE profile_id = ?", (new, old))

    for old, new in pcmap.items():
        if conn.execute("SELECT 1 FROM planner_context WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("DELETE FROM planner_context WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE planner_context SET id = ? WHERE id = ?", (new, old))

    if nmap or pcmap or ppmap:
        from treenode.core.planner import remap_planner_session_dict, remap_planner_state_key

        for row in list(conn.execute("SELECT key, value_json FROM planner_state")):
            old_key = row["key"]
            new_key = remap_planner_state_key(old_key, ppmap) if ppmap else old_key
            new_val = row["value_json"]
            if (new_key == "session" or new_key.startswith("session:")) and isinstance(new_val, str) and (nmap or pcmap):
                try:
                    parsed = json.loads(new_val)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    remapped = remap_planner_session_dict(parsed, nmap, pcmap)
                    new_val = json.dumps(remapped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            if new_key != old_key:
                if conn.execute("SELECT 1 FROM planner_state WHERE key = ?", (new_key,)).fetchone() is not None:
                    had_collision = True
                    conn.execute("DELETE FROM planner_state WHERE key = ?", (old_key,))
                else:
                    conn.execute("UPDATE planner_state SET key = ?, value_json = ? WHERE key = ?", (new_key, new_val, old_key))
            elif new_val != row["value_json"]:
                conn.execute("UPDATE planner_state SET value_json = ? WHERE key = ?", (new_val, old_key))

    for old, new in brmap.items():
        if conn.execute("SELECT 1 FROM node_branch WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("UPDATE node SET branch_id = ? WHERE branch_id = ?", (new, old))
            conn.execute("DELETE FROM node_branch WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE node_branch SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE node SET branch_id = ? WHERE branch_id = ?", (new, old))

    for old, new in nsmap.items():
        if conn.execute("SELECT 1 FROM node_snapshot WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("UPDATE node_branch SET base_snapshot_id = ? WHERE base_snapshot_id = ?", (new, old))
            conn.execute("DELETE FROM node_snapshot WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE node_snapshot SET id = ? WHERE id = ?", (new, old))
            conn.execute("UPDATE node_branch SET base_snapshot_id = ? WHERE base_snapshot_id = ?", (new, old))

    for old, new in dsmap.items():
        if conn.execute("SELECT 1 FROM db_snapshot WHERE id = ?", (new,)).fetchone() is not None:
            had_collision = True
            conn.execute("DELETE FROM db_snapshot WHERE id = ?", (old,))
        else:
            conn.execute("UPDATE db_snapshot SET id = ? WHERE id = ?", (new, old))

    # 5. Wikilinks in node.notes, text/node_link field_value rows, and node_snapshot.payload
    str_nmap = id_map.get("node")
    str_tmap = id_map.get("type")
    if str_nmap or str_tmap:
        for r in conn.execute("SELECT id, payload FROM node_snapshot"):
            updated = remap_snapshot_payload(r["payload"], str_nmap, str_tmap)
            if updated != r["payload"]:
                conn.execute("UPDATE node_snapshot SET payload = ? WHERE id = ?", (updated, r["id"]))
    if str_nmap:
        for r in conn.execute(
            "SELECT id, kind, default_value FROM field_def WHERE kind IN ('node_link', 'text') "
            "AND default_value IS NOT NULL"
        ):
            updated = remap_field_default(r["kind"], r["default_value"], str_nmap)
            if updated != r["default_value"]:
                conn.execute("UPDATE field_def SET default_value = ? WHERE id = ?", (updated, r["id"]))
        for r in conn.execute("SELECT id, notes FROM node WHERE notes LIKE '%[[%' AND notes LIKE '%#-%'"):
            updated = remap_wikilinks_text(r["notes"], str_nmap)
            if updated != r["notes"]:
                conn.execute("UPDATE node SET notes = ? WHERE id = ?", (updated, r["id"]))
        for r in conn.execute(
            "SELECT fv.node_id, fv.field_def_id, fv.value_text, fd.kind "
            "FROM field_value fv JOIN field_def fd ON fd.id = fv.field_def_id "
            "WHERE fd.kind IN ('node_link', 'text')"
        ):
            if r["kind"] == "node_link":
                mapped = str_nmap.get(r["value_text"])
                if mapped is not None:
                    conn.execute(
                        "UPDATE field_value SET value_text = ?, value_num = ? "
                        "WHERE node_id = ? AND field_def_id = ?",
                        (str(mapped), mapped, r["node_id"], r["field_def_id"]),
                    )
            elif "[[" in r["value_text"] and "#-" in r["value_text"]:
                updated = remap_wikilinks_text(r["value_text"], str_nmap)
                if updated != r["value_text"]:
                    conn.execute(
                        "UPDATE field_value SET value_text = ? WHERE node_id = ? AND field_def_id = ?",
                        (updated, r["node_id"], r["field_def_id"]),
                    )

    # 6. Remaining sync_outbox ops
    for r in conn.execute("SELECT seq, op_type, payload_json FROM sync_outbox"):
        payload = json.loads(r["payload_json"])
        if merged and r["op_type"] == "tx.replay" and any(
            replay_target(op) in merged for op in payload["ops"]
        ):
            # Keep the original IDs so the server rejects this replay as
            # it would have done in the same batch as the merged create.
            continue
        remapped = _remap_outbox_payload(r["op_type"], payload, id_map, def_kinds)
        new_json = json.dumps(remapped, ensure_ascii=False, separators=(",", ":"))
        if new_json != r["payload_json"]:
            conn.execute("UPDATE sync_outbox SET payload_json = ? WHERE seq = ?", (new_json, r["seq"]))

    # 7. Local undo_op and stashed undo_group.sync_ops_json (so undo/redo after sync works!)
    unsafe_groups = set()
    for r in conn.execute("SELECT group_id, seq, op FROM undo_op"):
        op = json.loads(r["op"])
        if merged and replay_target(op) in merged:
            # The server never made this edit. Reversing it would change
            # the other writer's row. Undo groups must remain atomic.
            unsafe_groups.add(r["group_id"])
            continue
        remapped = _remap_undo_op_dict(op, id_map, def_kinds)
        new_json = json.dumps(remapped, ensure_ascii=False, separators=(",", ":"))
        if new_json != r["op"]:
            conn.execute(
                "UPDATE undo_op SET op = ? WHERE group_id = ? AND seq = ?",
                (new_json, r["group_id"], r["seq"]),
            )
    conn.executemany("DELETE FROM undo_group WHERE id = ?", [(gid,) for gid in unsafe_groups])
    for r in conn.execute("SELECT id, sync_ops_json FROM undo_group WHERE sync_ops_json IS NOT NULL"):
        items = json.loads(r["sync_ops_json"])
        new_items = [
            {"type": it["type"], "payload": _remap_outbox_payload(it["type"], it["payload"], id_map, def_kinds)}
            for it in items
        ]
        new_json = json.dumps(new_items, ensure_ascii=False, separators=(",", ":"))
        if new_json != r["sync_ops_json"]:
            conn.execute("UPDATE undo_group SET sync_ops_json = ? WHERE id = ?", (new_json, r["id"]))

    # 8. Local sync_lww keys
    lww_updates: list[tuple[str, str, str, str]] = []
    for r in conn.execute("SELECT entity_key, ts, writer FROM sync_lww"):
        nk = _remap_lww_key(r["entity_key"], id_map)
        if nk != r["entity_key"]:
            lww_updates.append((r["entity_key"], nk, r["ts"], r["writer"]))
    for old_k, new_k, ts, writer in lww_updates:
        conn.execute("DELETE FROM sync_lww WHERE entity_key = ?", (old_k,))
        conn.execute(
            "INSERT INTO sync_lww(entity_key, ts, writer) VALUES (?, ?, ?) "
            "ON CONFLICT(entity_key) DO UPDATE SET ts = excluded.ts, writer = excluded.writer "
            "WHERE excluded.ts > sync_lww.ts "
            "   OR (excluded.ts = sync_lww.ts AND excluded.writer >= sync_lww.writer)",
            (new_k, ts, writer),
        )

    return had_collision


def _has_temp_rows(conn: sqlite3.Connection) -> bool:
    for table, cols in _TEMP_ID_COLUMNS.items():
        cond = " OR ".join(f"{_q(c)} < 0" for c in cols)
        if conn.execute(f"SELECT 1 FROM {_q(table)} WHERE {cond} LIMIT 1").fetchone() is not None:
            return True
    from treenode.core.planner import session_has_temp_ids

    for row in conn.execute("SELECT key, value_json FROM planner_state"):
        key = row["key"]
        if re.fullmatch(r"(?:config|session):-\d+", key):
            return True
        if (key == "session" or key.startswith("session:")) and "-" in row["value_json"]:
            try:
                if session_has_temp_ids(json.loads(row["value_json"])):
                    return True
            except (ValueError, TypeError):
                continue
    return False


def _validate_push(reply: dict[str, Any], expected: list[str]) -> None:
    """Do not retire operations on a partial, repeated or unrelated acknowledgement."""
    results = reply.get("results")
    if (not isinstance(results, list) or len(results) != len(expected)
            or any(not isinstance(item, dict) or not isinstance(item.get("op_id"), str)
                   or item.get("status") not in ("applied", "lww_skipped", "error")
                   for item in results)
            or {item["op_id"] for item in results} != set(expected)):
        raise SyncServerError("invalid sync push acknowledgements")
    mapping = reply.get("id_map")
    if not _valid_mapping(mapping):
        raise SyncServerError("invalid sync ID mapping")
    # Acknowledging a creation without its mapping can orphan later edits.
    # Older servers may not include per-operation mappings.
    for item in results:
        created = item.get("created", {})
        if not _valid_mapping(created) or any(
            mapping.get(kind, {}).get(uid) != sid
            for kind, entries in created.items() for uid, sid in entries.items() if uid.startswith("-")
        ):
            raise SyncServerError("inconsistent sync ID mapping")


_MAX_SAFE_INTEGER = 2**53 - 1  # JSON integers must round-trip through the browser.


def _valid_mapping(mapping: Any) -> bool:
    return isinstance(mapping, dict) and all(
        _ALL_SYNC_PKS.get(kind) == ("id",) and isinstance(entries, dict)
        and all(re.fullmatch(r"-?[0-9]+", uid) and type(sid) is int and 0 < sid <= _MAX_SAFE_INTEGER
                for uid, sid in entries.items())
        for kind, entries in mapping.items()
    )


def _valid_key(table: str, row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    for col in _ALL_SYNC_PKS[table]:
        value = row.get(col)
        if col in ("key", "tag", "source"):
            if not isinstance(value, str):
                return False
        elif type(value) is not int or abs(value) > _MAX_SAFE_INTEGER:
            return False
    return True


def _validate_pull(reply: dict[str, Any], *, since: int | None = None, file_uuid: str = "") -> None:
    """Validate the cursor and row identities before changing any replica data."""
    seq = reply.get("seq")
    if (type(seq) is not int or not 0 <= seq <= _MAX_SAFE_INTEGER
            or not isinstance(reply.get("file_uuid"), str)
            or not reply["file_uuid"] or not isinstance(reply.get("readonly"), bool)
            or not isinstance(reply.get("lww"), dict)
            or any(not isinstance(pair, list) or len(pair) != 2
                   or not all(isinstance(v, str) for v in pair) for pair in reply["lww"].values())):
        raise SyncServerError("invalid sync response metadata")
    if reply.get("full") is True:
        tables = reply.get("tables")
        version = reply.get("schema_version")
        # Older servers legitimately omit tables added after their schema.
        introduced = {"voice_readout": 11, "planner_context": 16, "planner_state": 16, "planner_profile": 17}
        if (not isinstance(tables, dict) or type(version) is not int
                or any(not isinstance(tables.get(t), list) for t in SYNC_TABLES
                       if version >= introduced.get(t, 0) or t in tables)):
            raise SyncServerError("incomplete sync snapshot")
        for table in SYNC_TABLES:
            seen = set()
            for row in tables.get(table, []):
                if not _valid_key(table, row):
                    raise SyncServerError("invalid sync snapshot key")
                key = tuple(row[k] for k in _ALL_SYNC_PKS[table])
                if key in seen:
                    raise SyncServerError("duplicate sync snapshot key")
                seen.add(key)
        return

    changes = reply.get("changes")
    if (reply.get("full") is not False or since is None or reply["file_uuid"] != file_uuid
            or not isinstance(changes, list) or since + len(changes) != seq):
        raise SyncServerError("invalid sync delta range or database")
    for expected, ch in enumerate(changes, since + 1):
        if not isinstance(ch, dict) or type(ch.get("seq")) is not int or ch["seq"] != expected:
            raise SyncServerError("out-of-order sync delta")
        table, pk, row = ch.get("table"), ch.get("pk"), ch.get("row")
        if (not isinstance(table, str) or table not in _ALL_SYNC_PKS
                or not _valid_key(table, pk)):
            raise SyncServerError("invalid sync table or key")
        if ch.get("op") == "d" and "row" in ch and row is None:
            continue
        if (ch.get("op") not in ("i", "u") or not _valid_key(table, row)
                or any(row.get(k) != pk[k] for k in _ALL_SYNC_PKS[table])):
            raise SyncServerError("invalid sync operation or mismatched row key")


def _upsert_row(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    keys = _ALL_SYNC_PKS[table]
    where = " AND ".join(f"{_q(k)} = ?" for k in keys)
    pk_vals = [row[k] for k in keys]
    exists = conn.execute(f"SELECT 1 FROM {_q(table)} WHERE {where}", pk_vals).fetchone() is not None
    if exists:
        non_pk = [c for c in row if c not in keys]
        if non_pk:
            sets = ", ".join(f"{_q(c)} = ?" for c in non_pk)
            conn.execute(
                f"UPDATE {_q(table)} SET {sets} WHERE {where}",
                [*[row[c] for c in non_pk], *pk_vals],
            )
    else:
        cols = list(row)
        conn.execute(
            f"INSERT INTO {_q(table)} ({', '.join(map(_q, cols))}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [row[c] for c in cols],
        )


def _delete_row(conn: sqlite3.Connection, table: str, pk: dict[str, Any]) -> None:
    keys = _ALL_SYNC_PKS[table]
    where = " AND ".join(f"{_q(k)} = ?" for k in keys)
    conn.execute(f"DELETE FROM {_q(table)} WHERE {where}", [pk[k] for k in keys])


def _observe_server_clock(store: Store, pull: dict[str, Any]) -> None:
    """Remember the newest edit pulled, so edits made here from now on are
    stamped after it whatever either device's clock says (inside active tx).

    A stamp far ahead of the server's clock was left by a device with a wrong
    date before the server bounded them (S32). Never follow that one."""
    now = pull.get("now")
    if not isinstance(now, str):
        return  # older server
    try:
        limit = (datetime.fromisoformat(now) + MAX_CLIENT_CLOCK_AHEAD).isoformat(timespec="microseconds")
        seen = max((ts for ts, _ in (pull.get("lww") or {}).values() if ts <= limit), default="")
        if seen > (store.meta_get("remote_clock") or ""):
            observe_utc(seen)
            store._meta_set("remote_clock", seen)
    except (TypeError, ValueError):
        return


def _apply_full_snapshot_tx(
    store: Store,
    snap: dict[str, Any],
    *,
    preserve_expanded: bool = True,
) -> None:
    """Replace all synced tables + LWW from a full server snapshot (inside active tx)."""
    conn = store.conn
    conn.execute("PRAGMA defer_foreign_keys = ON")
    expanded_map: dict[int, int] = {}
    if preserve_expanded:
        expanded_map = {
            r["id"]: r["expanded"] for r in conn.execute("SELECT id, expanded FROM node")
        }

    for table in reversed(SYNC_TABLES):
        conn.execute(f"DELETE FROM {_q(table)}")

    tables_data: dict[str, list[dict[str, Any]]] = snap.get("tables") or {}
    for table in SYNC_TABLES:
        rows = tables_data.get(table) or []
        if not rows:
            if table == "planner_profile":
                conn.execute(
                    "INSERT INTO planner_profile(id, name, position) VALUES (1, 'Default', 0)"
                )
            continue
        cols = list(rows[0].keys())
        sql = (
            f"INSERT INTO {_q(table)} ({', '.join(map(_q, cols))}) "
            f"VALUES ({', '.join('?' * len(cols))})"
        )
        if table == "node" and expanded_map:
            batch = []
            for r in rows:
                exp = expanded_map.get(r["id"], r.get("expanded", 0))
                batch.append([exp if c == "expanded" else r[c] for c in cols])
            conn.executemany(sql, batch)
        else:
            conn.executemany(sql, [[r[c] for c in cols] for r in rows])

    conn.execute("DELETE FROM sync_lww")
    lww = snap.get("lww") or {}
    if lww:
        conn.executemany(
            "INSERT INTO sync_lww(entity_key, ts, writer) VALUES (?, ?, ?)",
            [(k, v[0], v[1]) for k, v in lww.items()],
        )

    file_uuid = str(snap.get("file_uuid") or "")
    if file_uuid != store.meta_get("remote_file_uuid", ""):
        conn.execute("DELETE FROM sync_id_map WHERE client_id = ?", (store.meta_get("remote_client_id"),))
    store._meta_set("remote_file_uuid", file_uuid)
    store._meta_set("remote_seq", str(int(snap.get("seq", 0))))
    store._meta_set("remote_last_synced_at", monotonic_utc_now())
    store._meta_set("remote_readonly", "1" if snap.get("readonly") else "0")
    store._meta_del("remote_need_full_pull")
    _observe_server_clock(store, snap)


def _apply_changes_tx(
    store: Store,
    pull: dict[str, Any],
    *,
    preserve_expanded: bool = True,
) -> int:
    """Apply incremental `sync_change` deltas + LWW merge (inside active tx)."""
    conn = store.conn
    conn.execute("PRAGMA defer_foreign_keys = ON")
    changes: list[dict[str, Any]] = pull.get("changes") or []

    # Our optimistic rows can already own a name/shortcut used transiently by
    # another row in the delta. SQLite checks UNIQUE immediately, even with
    # deferred foreign keys. Apply just the final images for these tables,
    # freeing all touched names first so swaps work in either order.
    unique_tables = {"type", "bookmark", "saved_search", "voice_readout",
                     "planner_profile", "planner_context", "node_branch"}
    final = {(ch["table"], ch["pk"]["id"]): ch for ch in changes if ch["table"] in unique_tables}
    for (table, _), ch in final.items():
        _delete_row(conn, table, ch["pk"])

    for ch in changes:
        table = ch["table"]
        if table in unique_tables:
            if final[table, ch["pk"]["id"]] is ch and ch["op"] != "d":
                _upsert_row(conn, table, ch["row"])
            continue
        op = ch["op"]
        row = ch.get("row")
        if op == "d" or row is None:
            _delete_row(conn, table, ch["pk"])
        else:
            if table == "node" and preserve_expanded:
                cur = conn.execute("SELECT expanded FROM node WHERE id = ?", (row["id"],)).fetchone()
                if cur is not None:
                    row = {**row, "expanded": cur["expanded"]}
            _upsert_row(conn, table, row)

    lww = pull.get("lww") or {}
    if lww:
        conn.executemany(
            "INSERT INTO sync_lww(entity_key, ts, writer) VALUES (?, ?, ?) "
            "ON CONFLICT(entity_key) DO UPDATE SET ts = excluded.ts, writer = excluded.writer "
            "WHERE excluded.ts > sync_lww.ts "
            "   OR (excluded.ts = sync_lww.ts AND excluded.writer >= sync_lww.writer)",
            [(k, v[0], v[1]) for k, v in lww.items()],
        )

    cur_seq = int(store.meta_get("remote_seq", "0") or "0")
    new_seq = int(pull.get("seq", cur_seq))
    if new_seq > cur_seq:
        store._meta_set("remote_seq", str(new_seq))
    store._meta_set("remote_file_uuid", str(pull.get("file_uuid") or ""))
    store._meta_set("remote_last_synced_at", monotonic_utc_now())
    store._meta_set("remote_readonly", "1" if pull.get("readonly") else "0")
    _observe_server_clock(store, pull)
    return len(changes)


# =============================================================================
# Public API: clone_remote & sync_once
# =============================================================================

def fetch_remote_events(
    remote_url: str, *, node_id: int | None = None, source: str = "all", query: str = "",
    before_id: int | None = None, limit: int = 200, auth: tuple[str, str] | None = None,
    ca_cert: str | Path | None = None, transport: Transport | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch one server history page without changing the replica's local log."""
    params = {"node_id": node_id, "source": source, "q": query, "before_id": before_id, "limit": limit}
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
    result = _http_json("GET", f"{remote_url}/api/events?{qs}",
                        auth=auth or load_auth(remote_url), ca_cert=ca_cert or load_ca_cert(remote_url),
                        transport=transport)
    rows = result.get("events")
    if not result.get("ok") or not isinstance(rows, list) or not all(
        isinstance(row, dict) and {"id", "label", "source", "created_at"} <= row.keys() for row in rows
    ):
        raise SyncServerError("server returned invalid event history")
    return rows, bool(rows and result.get("has_more"))


def list_remote_mounts(
    url: str,
    *,
    username: str | None = None,
    password: str | None = None,
    ca_cert: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> list[RemoteMount] | None:
    """Return available mounts, or None when the URL has no mount-list endpoint."""
    clean_url, embedded_user, embedded_password = normalize_remote_url(url)
    if username is None:
        username, password = embedded_user, embedded_password
    auth = (username, password or "") if username is not None else load_auth(clean_url)
    try:
        payload = _http_json(
            "GET", f"{clean_url}/api/mounts", auth=auth,
            ca_cert=ca_cert or load_ca_cert(clean_url), timeout=timeout, transport=transport,
        )
    except SyncNotFoundError:
        return None

    items = payload.get("mounts")
    if not isinstance(items, list):
        raise SyncServerError("server did not return a valid database list")
    mounts = []
    for item in items:
        if not isinstance(item, dict) or "error" in item:
            continue
        name = item.get("name")
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
            mounts.append(RemoteMount(name, bool(item.get("readonly"))))
    return mounts


def clone_remote(
    url: str,
    local_path: str | Path,
    *,
    username: str | None = None,
    password: str | None = None,
    ca_cert: str | Path | None = None,
    save_credentials: bool = True,
    remotes_file: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> SyncResult:
    """Clone a remote `treenode-web` database into a new local SQLite replica."""
    clean_url, emb_u, emb_p = normalize_remote_url(url)
    dest = Path(local_path).expanduser()
    if dest.exists() or dest.is_symlink():
        raise ValidationError(f"destination already exists: {dest}")

    auth: tuple[str, str] | None = None
    explicit_auth = False
    if username is not None:
        auth = (username, password or "")
        explicit_auth = True
    elif emb_u is not None:
        auth = (emb_u, emb_p or "")
        explicit_auth = True
    else:
        auth = load_auth(clean_url, path=remotes_file)

    eff_ca = ca_cert or load_ca_cert(clean_url, path=remotes_file)

    snap = _http_json(
        "GET", f"{clean_url}/api/sync/full",
        auth=auth, ca_cert=eff_ca, timeout=timeout, transport=transport,
    )
    _validate_pull(snap)

    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        dest.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise ValidationError(f"destination already exists: {dest}") from None
    try:
        store = Store.open(dest, readonly=False)
        try:
            # Closing the store rolls back any uncommitted snapshot writes.
            store.conn.execute("BEGIN IMMEDIATE")
            store._meta_set("remote_url", clean_url)
            store._meta_set("remote_client_id", str(uuid.uuid4()))
            store._meta_set("remote_next_temp_id", "-1")
            _apply_full_snapshot_tx(store, snap, preserve_expanded=False)
            store.conn.execute("COMMIT")
        finally:
            store.close()
    except BaseException:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    if save_credentials and ((explicit_auth and auth is not None) or ca_cert is not None):
        save_auth(
            clean_url,
            auth[0] if (explicit_auth and auth is not None) else None,
            auth[1] if (explicit_auth and auth is not None) else None,
            ca_cert=ca_cert,
            path=remotes_file,
        )

    return SyncResult(
        pushed=0,
        pulled_changes=sum(len(v) for v in (snap.get("tables") or {}).values()),
        pulled_full=True,
        seq=int(snap.get("seq", 0)),
        changed=True,
        pending=0,
        readonly=bool(snap.get("readonly")),
    )


def sync_once(
    store: Store,
    *,
    username: str | None = None,
    password: str | None = None,
    ca_cert: str | Path | None = None,
    remotes_file: Path | None = None,
    force_full: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> SyncResult:
    """Run one bidirectional push + pull sync pass on a replica `Store`.

    Never holds a SQLite transaction across network I/O, so concurrent local TUI
    edits are safe and non-blocking."""
    with store.read_snapshot(sync=True):
        info = store.remote_info()
    if info is None:
        raise ValidationError("database is not linked to a remote (use `treenode clone` or `treenode remote set-url`)")

    remote_url = info["url"]
    client_id = info["client_id"]
    if not client_id:
        client_id = str(uuid.uuid4())
        store.set_remote(remote_url, client_id=client_id)

    auth: tuple[str, str] | None
    if username is not None:
        auth = (username, password or "")
    else:
        auth = load_auth(remote_url, path=remotes_file)
    eff_ca = ca_cert or load_ca_cert(remote_url, path=remotes_file)

    result = SyncResult(seq=info["seq"], readonly=info["readonly"])

    def same_remote(current: dict[str, Any] | None) -> bool:
        return bool(current and current["url"] == remote_url and current["client_id"] == client_id
                    and current["file_uuid"] == info["file_uuid"])

    def superseded(current: dict[str, Any] | None) -> SyncResult:
        # Another process changed the target or already handled the batch.
        # Leave any remaining operations for a retry with their original IDs.
        if current:
            return SyncResult(seq=current["seq"], pending=current["pending"], readonly=current["readonly"])
        return SyncResult()

    first_uuid = None
    if info["pending"] and (info["readonly"] or not info["file_uuid"]):
        # A pull would replace pending edits. Only check for restored access
        # until we can push the original operations and then pull safely.
        meta = _http_json("GET", f"{remote_url}/api/meta", auth=auth, ca_cert=eff_ca,
                          timeout=timeout, transport=transport)
        if meta.get("readonly", True):
            raise SyncReadOnlyError()
        if not info["file_uuid"]:
            # A fresh "remote set-url" has never pulled a server cursor.
            # Bind its first batch before sending, including across lost replies.
            first_uuid = meta.get("file_uuid")
            if not isinstance(first_uuid, str) or not first_uuid:
                raise SyncServerError("missing remote database identity")

    # Mark the exact batch before I/O so another connection cannot undo it as unsent.
    outbox_rows = []
    if info["pending"]:
        store.conn.execute("BEGIN IMMEDIATE")
        try:
            store._sync()
            current = store.remote_info()
            if not same_remote(current) or current["seq"] != info["seq"]:
                store.conn.execute("COMMIT")
                return superseded(current)
            if first_uuid:
                # Existing permanent IDs from an unrelated local database
                # could silently target different rows on this server.
                if first_uuid != store.file_uuid() and any(
                    store.scalar(f"SELECT 1 FROM {_q(table)} WHERE id > ? LIMIT 1",
                                 (1 if table in ("type", "planner_profile") else 0,))
                    for table, keys in _ALL_SYNC_PKS.items() if keys == ("id",)
                ):
                    raise SyncServerError("local rows belong to a different database; clone the remote separately")
                store._meta_set("remote_file_uuid", first_uuid)
                store._meta_set("remote_need_full_pull", "1")
                info["file_uuid"] = first_uuid
                info["need_full_pull"] = True
            store.conn.execute("UPDATE sync_outbox SET attempted = 1 WHERE attempted = 0")
            outbox_rows = store.read(
                "SELECT op_id, op_type, ts, payload_json FROM sync_outbox ORDER BY seq"
            )
            store.conn.execute("COMMIT")
        except BaseException:
            store.conn.execute("ROLLBACK")
            raise
    need_full_pull = bool(force_full or info["need_full_pull"])

    # ---- 2. Push pending outbox if non-empty --------------------------------
    if outbox_rows:
        batch = [
            {
                "op_id": r["op_id"],
                "type": r["op_type"],
                "ts": r["ts"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in outbox_rows
        ]
        if any(o["type"].startswith(_STRUCTURAL_PREFIXES) for o in batch):
            need_full_pull = True

        try:
            push_resp = _http_json(
                "POST",
                f"{remote_url}/api/sync/push",
                auth=auth,
                ca_cert=eff_ca,
                body_obj={
                    "client_id": client_id,
                    "ops": batch,
                    "file_uuid": info["file_uuid"],
                    "base_seq": info["seq"],
                },
                timeout=timeout,
                transport=transport,
            )
        except SyncReadOnlyError:
            # The mount can switch to read-only between two sync passes.
            # Do not clear or replay the outbox on a refused write.
            with store._write_transaction():
                if same_remote(store.remote_info()):
                    store._meta_set("remote_readonly", "1")
            raise
        if push_resp.get("ok") is not True:
            raise SyncServerError(str(push_resp.get("error") or "sync push failed"))

        if push_resp.get("stale_base"):
            need_full_pull = True

        pushed_ids = [o["op_id"] for o in batch]
        _validate_push(push_resp, pushed_ids)
        # Legacy servers can return permanent IDs as mapping sources.
        # Never merge or delete a real local row on such a response.
        id_map: dict[str, dict[str, int]] = {}
        for kind, entries in (push_resp.get("id_map") or {}).items():
            for old, new in entries.items():
                if int(old) < 0 < int(new):
                    id_map.setdefault(kind, {})[old] = new
        op_results: list[dict[str, Any]] = push_resp.get("results") or []
        by_id = {o["op_id"]: o for o in batch}
        merged = {
            (kind, uid) for r in op_results if r.get("merged") is True
            for kind, entries in r.get("created", {}).items()
            if kind in ("type", "planner_profile", "saved_search", "voice_readout", "planner_context")
            for uid in entries if uid.startswith("-")
        }

        new_conflicts: list[dict[str, Any]] = []
        now = monotonic_utc_now()
        for r in op_results:
            st = r.get("status")
            if st in ("lww_skipped", "error"):
                need_full_pull = True
                oid = str(r.get("op_id") or "")
                orig = by_id.get(oid)
                reason = str(r.get("reason") or r.get("error") or "superseded by a newer change")
                new_conflicts.append({
                    "created_at": now,
                    "op_id": oid,
                    "op_type": orig["type"] if orig else "unknown",
                    "reason": reason,
                    "payload": orig["payload"] if orig else {},
                })

        # Commit pushed outbox removal, ID remapping, and conflicts atomically
        store.conn.execute("BEGIN IMMEDIATE")
        try:
            store._sync()
            store.conn.execute("PRAGMA defer_foreign_keys = ON")
            placeholders = ",".join("?" * len(pushed_ids))
            current = store.remote_info()
            if not same_remote(current):
                store.conn.execute("COMMIT")
                return superseded(current)
            removed = store.conn.execute(
                f"DELETE FROM sync_outbox WHERE op_id IN ({placeholders})",
                pushed_ids,
            ).rowcount
            if removed != len(pushed_ids):
                # A competing sync already committed some or all receipts.
                store.conn.execute("ROLLBACK")
                return superseded(current)
            if id_map:
                if _remap_local_sqlite(store.conn, id_map, merged) or merged:
                    need_full_pull = True
                # The UI or another process can see the remap before the pull finishes.
                store.conn.executemany(
                    "INSERT OR REPLACE INTO sync_id_map(client_id, entity_kind, client_uid, server_id) "
                    "VALUES (?, ?, ?, ?)",
                    [(client_id, kind, old, new) for kind, entries in id_map.items()
                     for old, new in entries.items()],
                )
            for c in new_conflicts:
                store.conn.execute(
                    "INSERT INTO sync_conflict(created_at, op_id, op_type, reason, payload_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        c["created_at"],
                        c["op_id"],
                        c["op_type"],
                        c["reason"],
                        json.dumps(c["payload"], ensure_ascii=False, separators=(",", ":")),
                    ),
                )
            remaining = int(store.scalar("SELECT COUNT(*) FROM sync_outbox") or 0)
            if remaining == 0 and _has_temp_rows(store.conn):
                need_full_pull = True
            if need_full_pull:
                store._meta_set("remote_need_full_pull", "1")
            sync_epoch = int(store.meta_get("remote_sync_epoch", "0") or "0") + 1
            store._meta_set("remote_sync_epoch", str(sync_epoch))
            store.conn.execute("COMMIT")
            store.index.rebuild()
            store.version += 1
        except BaseException:
            store.conn.execute("ROLLBACK")
            store.index.rebuild()
            raise

        result.pushed = len(batch)
        result.remapped = id_map
        result.conflicts = new_conflicts
        if id_map:
            result.changed = True

    # ---- 3. Pull latest server state (full or incremental delta) ------------
    with store.read_snapshot(sync=True):
        current = store.remote_info()
        cur_epoch = store.meta_get("remote_sync_epoch", "0") or "0"
    if not same_remote(current):
        return superseded(current)
    cur_uuid = current["file_uuid"]
    cur_seq = current["seq"]
    request_full = need_full_pull or current["need_full_pull"] or not cur_uuid
    if request_full:
        pull_url = f"{remote_url}/api/sync/full"
    else:
        qs = urllib.parse.urlencode({"since": cur_seq, "file_uuid": cur_uuid})
        pull_url = f"{remote_url}/api/sync/pull?{qs}"

    pull = _http_json("GET", pull_url, auth=auth, ca_cert=eff_ca, timeout=timeout, transport=transport)

    _validate_pull(pull, since=None if request_full else cur_seq, file_uuid=cur_uuid)

    # Apply pulled state only if outbox is empty (avoid overwriting concurrent local edits)
    store.conn.execute("BEGIN IMMEDIATE")
    try:
        store._sync()
        pending = int(store.scalar("SELECT COUNT(*) FROM sync_outbox") or 0)
        # A second TUI process may have synced this replica while our HTTP
        # request was in flight. Never replay older rows over its newer cursor.
        current = store.remote_info()
        now_epoch = store.meta_get("remote_sync_epoch", "0") or "0"
        if (current is None or current["url"] != remote_url or current["client_id"] != client_id
                or current["seq"] != cur_seq or current["file_uuid"] != cur_uuid
                or now_epoch != cur_epoch
                or (current["need_full_pull"] and not request_full)):
            store.conn.execute("COMMIT")
            result.seq = current["seq"] if current else 0
            result.pending = pending
            result.readonly = bool(current and current["readonly"])
            return result
        if pending == 0:
            if pull.get("full"):
                _apply_full_snapshot_tx(store, pull, preserve_expanded=True)
                result.pulled_full = True
                result.pulled_changes = sum(len(v) for v in (pull.get("tables") or {}).values())
                result.changed = True
            else:
                n = _apply_changes_tx(store, pull, preserve_expanded=True)
                result.pulled_changes = n
                if n > 0:
                    result.changed = True
        else:
            # Concurrent edits prevented applying this pull, but the mount's
            # access mode is still authoritative for further local edits.
            store._meta_set("remote_readonly", "1" if pull.get("readonly") else "0")
        result.seq = int(store.meta_get("remote_seq", "0") or "0")
        result.pending = pending
        result.readonly = bool(pull.get("readonly"))
        store.conn.execute("COMMIT")
        if result.changed:
            store.index.rebuild()
            store.version += 1
    except BaseException:
        store.conn.execute("ROLLBACK")
        store.index.rebuild()
        raise

    return result
