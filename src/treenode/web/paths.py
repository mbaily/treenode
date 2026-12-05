"""Locations shared by treenode-web and treenode-ctl."""

import os
import secrets
from pathlib import Path

DEFAULT_PORT = 3109


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "treenode"


def token_file() -> Path:
    return config_dir() / "web-token"


def auth_secret_file() -> Path:
    """HMAC signing key for persistent browser session cookies (mode 0600)."""
    return config_dir() / "web-auth-secret"


def mounts_file() -> Path:
    """Name -> database file mappings served by treenode-web (survive restarts)."""
    return config_dir() / "web-mounts.json"


def toasts_file() -> Path:
    """Which web app toasts are shown: one entry per toast id, kept up to date
    by treenode-web (new toasts are added as on; your choices are kept)."""
    return config_dir() / "web-toasts.json"


def default_url() -> str:
    return os.environ.get("TREENODE_WEB_URL") or f"http://127.0.0.1:{DEFAULT_PORT}"


def ensure_token(path: Path) -> str:
    """Read the admin token, creating it (mode 0600) if missing."""
    if path.exists():
        token = path.read_text().strip()
        if token:
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return token
