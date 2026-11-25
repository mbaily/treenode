"""rename_db.py: moves a database with its -wal/-shm, safely."""

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from treenode.core import ops
from treenode.core.store import Store

SCRIPT = Path(__file__).resolve().parent.parent / "rename_db.py"


def run(*args, env=None):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True,
                          text=True, env=env, timeout=60)


def make(path: Path, *names: str) -> None:
    s = Store.open(path)
    for n in names:
        ops.create_node(s, n)
    s.close()


def crashed_copy(src_dir: Path, dst: Path) -> None:
    """A database whose -wal still holds committed data (as after a crash)."""
    live = src_dir / "live.db"
    s = Store.open(live)
    ops.create_node(s, "only in the wal")
    for suffix in ("", "-wal", "-shm"):          # snapshot while still open
        shutil.copy(f"{live}{suffix}", f"{dst}{suffix}")
    s.close()


def names_in(path: Path) -> list[str]:
    s = Store.open(path)
    try:
        return [s.index.get(i).name for i in s.index.roots()]
    finally:
        s.close()


def test_rename_keeps_data_from_the_wal(tmp_path):
    (tmp_path / "src").mkdir()
    old = tmp_path / "treenode.db"
    crashed_copy(tmp_path / "src", old)
    assert Path(f"{old}-wal").stat().st_size > 0
    r = run(old, "my_lists.db")
    assert r.returncode == 0, r.stderr
    assert not any(Path(f"{old}{s}").exists() for s in ("", "-wal", "-shm"))
    new = tmp_path / "my_lists.db"
    assert names_in(new) == ["only in the wal"]


def test_no_checkpoint_moves_all_three(tmp_path):
    (tmp_path / "src").mkdir()
    old = tmp_path / "a.db"
    crashed_copy(tmp_path / "src", old)
    r = run(old, tmp_path / "b.db", "--no-checkpoint")
    assert r.returncode == 0, r.stderr
    assert "(b.db, b.db-wal, b.db-shm)" in r.stdout
    assert names_in(tmp_path / "b.db") == ["only in the wal"]


def test_refuses_when_open_or_target_exists(tmp_path):
    old = tmp_path / "a.db"
    make(old, "x")
    held = Store.open(old)                         # e.g. the TUI or web service
    r = run(old, "b.db")
    held.close()
    assert r.returncode != 0 and "is open" in r.stderr and f"pid " in r.stderr
    assert old.exists()
    make(tmp_path / "b.db", "y")
    r = run(old, "b.db")
    assert r.returncode != 0 and "refusing to overwrite" in r.stderr
    assert names_in(tmp_path / "b.db") == ["y"]
    r = run(tmp_path / "missing.db", "c.db")
    assert r.returncode != 0 and "does not exist" in r.stderr
    r = run(old, tmp_path / "nodir" / "c.db")
    assert r.returncode != 0 and "folder" in r.stderr


def test_mentions_web_mounts(tmp_path):
    old = tmp_path / "a.db"
    make(old, "x")
    cfg = tmp_path / "cfg" / "treenode"
    cfg.mkdir(parents=True)
    (cfg / "web-mounts.json").write_text(json.dumps(
        {"mounts": [{"name": "lists", "path": str(old.resolve()), "readonly": False}]}))
    import os
    r = run(old, "b.db", env=os.environ | {"XDG_CONFIG_HOME": str(tmp_path / "cfg")})
    assert r.returncode == 0, r.stderr
    assert f"treenode-ctl remove lists && treenode-ctl add {tmp_path / 'b.db'} lists" in r.stdout


def test_new_name_without_extension_keeps_the_old_one(tmp_path):
    make(tmp_path / "treenode.db", "x")
    r = run(tmp_path / "treenode.db", "my_lists")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "my_lists.db").exists() and not (tmp_path / "my_lists").exists()
    r = run(tmp_path / "my_lists.db", "other.sqlite")      # an explicit extension is used as given
    assert r.returncode == 0 and (tmp_path / "other.sqlite").exists()
    (tmp_path / "noext").write_bytes((tmp_path / "other.sqlite").read_bytes())
    (tmp_path / "other.sqlite").unlink()
    r = run(tmp_path / "noext", "named.db")                 # fixing a file that lost its extension
    assert r.returncode == 0 and (tmp_path / "named.db").exists()


def test_move_to_another_filesystem(tmp_path, monkeypatch):
    """Simulate a cross-device move (EXDEV) by making the device ids differ."""
    import importlib.util, os as _os
    spec = importlib.util.spec_from_file_location("rename_db", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "src").mkdir()
    old = tmp_path / "a.db"
    crashed_copy(tmp_path / "src", old)
    dest = tmp_path / "other_fs"
    dest.mkdir()
    real_stat = _os.stat

    class FakeStat:
        def __init__(self, st, dev):
            self._st, self.st_dev = st, dev

        def __getattr__(self, k):
            return getattr(self._st, k)

    def fake_stat(p, *a, **k):
        st = real_stat(p, *a, **k)
        return FakeStat(st, 999) if str(p).startswith(str(dest)) else st
    monkeypatch.setattr(mod.os, "stat", fake_stat)
    assert mod.main([str(old), str(dest / "b.db"), "--no-checkpoint"]) == 0
    assert not any(Path(f"{old}{s}").exists() for s in ("", "-wal", "-shm"))
    assert sorted(p.name for p in dest.iterdir()) == ["b.db", "b.db-shm", "b.db-wal"]
    assert names_in(dest / "b.db") == ["only in the wal"]
