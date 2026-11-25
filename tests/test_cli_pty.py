"""Launch the real CLI in a pseudo-terminal and drive it with keystrokes."""

import os
import pty
import select
import sqlite3
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")


def drive(args, keys, env_extra, timeout=20.0):
    master, slave = pty.openpty()
    env = os.environ | {"TERM": "xterm-256color", "COLUMNS": "100", "LINES": "30"} | env_extra
    proc = subprocess.Popen([sys.executable, "-m", "treenode.cli", *args], stdin=slave,
                            stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    out = bytearray()

    def pump(seconds):
        end = time.time() + seconds
        while time.time() < end:
            r, _, _ = select.select([master], [], [], 0.05)
            if r:
                try:
                    out.extend(os.read(master, 65536))
                except OSError:
                    return

    pump(2.5)  # startup
    for k in keys:
        os.write(master, k.encode() if isinstance(k, str) else k)
        pump(0.4)
    deadline = time.time() + timeout
    while proc.poll() is None and time.time() < deadline:
        pump(0.2)
    if proc.poll() is None:
        proc.kill()
    os.close(master)
    return proc.wait(), out.decode(errors="replace")


def test_cli_create_and_quit(tmp_path):
    db = tmp_path / "real.db"
    cfg = tmp_path / "cfg"
    rc, out = drive([str(db)], ["o", "Hello #pty\r", "a", "child\r", "ZZ"],
                    {"XDG_CONFIG_HOME": str(cfg)})
    assert rc == 0, out[-2000:]
    names = [r[0] for r in sqlite3.connect(db).execute("SELECT name FROM node ORDER BY id")]
    assert names == ["Hello #pty", "child"]
    assert (cfg / "treenode" / "config.json").exists()


def test_cli_readonly_missing_file(tmp_path):
    r = subprocess.run([sys.executable, "-m", "treenode.cli", str(tmp_path / "nope.db"), "--readonly"],
                       capture_output=True, text=True,
                       env=os.environ | {"XDG_CONFIG_HOME": str(tmp_path)})
    assert r.returncode == 1 and "no such file" in r.stderr


def test_cli_not_a_database(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_text("this is not sqlite")
    r = subprocess.run([sys.executable, "-m", "treenode.cli", str(bad)], capture_output=True,
                       text=True, env=os.environ | {"XDG_CONFIG_HOME": str(tmp_path)})
    assert r.returncode == 1 and "treenode:" in r.stderr
    assert "not a database" in r.stderr
    assert not list(tmp_path.glob("bad.db.bak-*"))


def test_cli_notes_in_real_editor(tmp_path):
    db = tmp_path / "ed.db"
    script = tmp_path / "fake-editor.sh"
    script.write_text('#!/bin/sh\nprintf "written by editor #ed\\n" > "$1"\n')
    script.chmod(0o755)
    rc, out = drive([str(db)], ["o", "Node\r", "E", "ZZ"],
                    {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "EDITOR": str(script),
                     "VISUAL": ""})
    assert rc == 0, out[-2000:]
    c = sqlite3.connect(db)
    assert c.execute("SELECT notes FROM node").fetchone()[0] == "written by editor #ed"
    assert c.execute("SELECT tag FROM node_tag").fetchall() == [("ed",)]


def test_cli_vim_keys_in_real_terminal(tmp_path):
    db = tmp_path / "keys.db"
    keys = [
        "o", "A\r", "o", "B\r", "o", "C\r",
        "K",                 # shift+k: C above B
        ">",                 # indent C under A
        "gg", "#", "#tag\r",  # manual tag on A
        ":", "new Node\r", "child\r",   # palette with args, then name prompt
        "G", "dd",           # delete last row (no children)
        "u",                 # undo it
        "/", "B\r",          # search
        "\x12",              # ctrl+r: redo the delete
        "\x1b",              # escape
        "ZZ",
    ]
    rc, out = drive([str(db)], keys, {"XDG_CONFIG_HOME": str(tmp_path / "cfg")})
    assert rc == 0, out[-3000:]
    c = sqlite3.connect(db)
    rows = c.execute("SELECT n.name, p.name, n.position FROM node n LEFT JOIN node p "
                     "ON p.id = n.parent_id WHERE n.deleted_at IS NULL ORDER BY n.id").fetchall()
    assert rows == [("A", None, 0), ("C", "A", 0), ("child", "A", 1)]
    assert c.execute("SELECT name FROM node WHERE deleted_at IS NOT NULL").fetchall() == [("B",)]
    assert c.execute("SELECT tag, source FROM node_tag").fetchall() == [("tag", "manual")]


def test_cli_second_instance_fails_fast(tmp_path):
    from treenode.core.store import Store
    db = tmp_path / "lock.db"
    s = Store.open(db)
    try:
        r = subprocess.run([sys.executable, "-m", "treenode.cli", str(db)], capture_output=True,
                           text=True, timeout=30, env=os.environ | {"XDG_CONFIG_HOME": str(tmp_path)})
    finally:
        s.close()
    assert r.returncode == 1
    assert "open in another treenode" in r.stderr
    assert not list(tmp_path.glob("lock.db.bak-*"))


def test_cli_backup_on_start(tmp_path):
    db = tmp_path / "b.db"
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    assert drive([str(db)], ["ZZ"], env)[0] == 0
    assert not list(tmp_path.glob("b.db.bak-*"))      # new file: nothing to back up
    assert drive([str(db)], ["ZZ"], env)[0] == 0
    assert len(list(tmp_path.glob("b.db.bak-*"))) == 1


def test_cli_ctrl_g_edit_node_in_real_editor(tmp_path):
    db = tmp_path / "g.db"
    script = tmp_path / "ed.sh"
    script.write_text('#!/bin/sh\nsed -i -e "s/^Name: .*/Name: Edited #e/" '
                      '-e "s/^Tags:.*/Tags: #t1 #t2/" "$1"\n')
    script.chmod(0o755)
    rc, out = drive([str(db)], ["o", "Orig\r", "e", "\x07", "q", "ZZ"],
                    {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "EDITOR": str(script), "VISUAL": ""})
    assert rc == 0, out[-2000:]
    c = sqlite3.connect(db)
    assert c.execute("SELECT name FROM node").fetchall() == [("Edited #e",)]
    assert sorted(c.execute("SELECT tag, source FROM node_tag").fetchall()) == [
        ("e", "parsed"), ("t1", "manual"), ("t2", "manual")]
