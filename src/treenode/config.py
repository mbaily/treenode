"""Global user preferences (SPEC §13): a hand-editable JSON file."""

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "editor": None,
    "undo_depth": 1000,
    "backup": {"enabled": True, "keep": 5},
    "default_currency": "AUD",
    "date_format": "%Y-%m-%d",
    "datetime_format": "%Y-%m-%d %H:%M",
    "tree": {"show_tags": True, "row_fields": [], "indent": 2},
    "sync": {"auto": True, "interval": 5, "ca_cert": None},
    "keybindings": {},
}


# keys from older versions that are accepted silently but no longer used
IGNORED_KEYS = {"theme", "confirm_bulk_delete_over"}


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "treenode" / "config.json"


@dataclass
class Config:
    data: dict[str, Any]
    path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    @property
    def editor(self) -> str:
        return self.data["editor"] or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"


def _merge(defaults: dict, user: dict, prefix: str, warnings: list[str]) -> dict:
    out = copy.deepcopy(defaults)
    for key, val in user.items():
        if key in IGNORED_KEYS and not prefix:
            continue
        if key not in defaults:
            warnings.append(f"unknown config key {prefix}{key}")
            continue
        d = defaults[key]
        if isinstance(d, dict) and key != "keybindings":
            if isinstance(val, dict):
                out[key] = _merge(d, val, f"{prefix}{key}.", warnings)
            else:
                warnings.append(f"config {prefix}{key} should be an object")
        elif d is None:
            if val is None or isinstance(val, str):
                out[key] = val
            else:
                warnings.append(f"config {prefix}{key} should be a string or null; using default")
        elif isinstance(val, type(d)) and not (isinstance(val, bool) and not isinstance(d, bool)):
            if isinstance(d, int) and not isinstance(d, bool) and val < 0:
                warnings.append(f"config {prefix}{key} cannot be negative; using default")
            elif isinstance(d, list) and not all(isinstance(x, str) for x in val):
                warnings.append(f"config {prefix}{key} must be a list of strings; using default")
            else:
                out[key] = val
        else:
            warnings.append(f"config {prefix}{key} has wrong type; using default")
    return out


def load_config(path: Path | None = None, create: bool = True) -> Config:
    path = path or config_path()
    warnings: list[str] = []
    user: dict = {}
    if path.exists():
        try:
            user = json.loads(path.read_text())
            if not isinstance(user, dict):
                raise ValueError("top level must be an object")
        except (ValueError, OSError) as e:
            warnings.append(f"could not read {path}: {e}; using defaults")
            user = {}
    elif create:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULTS, indent=2) + "\n")
        except OSError as e:
            warnings.append(f"could not create {path}: {e}")
    return Config(_merge(DEFAULTS, user, "", warnings), path, warnings)
