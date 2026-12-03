"""Filesystem, atomic-write, permission, encoding, and OS edge-case tests for
TUI (`:export` / `:import`), CLI (`treenode export` / `treenode import`), and
`treenode.io` (`export_file` / `import_file` / `write_text_atomic`)."""

from __future__ import annotations

import errno
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from uihelp import run_ui

from treenode.cli import main as cli_main
from treenode.core import ops
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.io import export_file, export_text, import_file, write_text_atomic


def _sample_store() -> Store:
    s = Store.memory()
    task = ops.create_type(s, "Task", icon="★", color="cyan")
    score = ops.add_field_def(s, "type", task, "score", "integer")
    r = ops.create_node(s, "Root Café #work", notes="line 1\n日本語")
    c = ops.create_node(s, "Child Item", r, type_id=task)
    ops.set_field_value(s, c, score, "42")
    ops.set_bookmark(s, c, letter="a", name="Main")
    return s


def _save_to_disk(src: Store, path: Path) -> None:
    disk = Store.open(path)
    try:
        src.conn.backup(disk.conn)
    finally:
        disk.close()


# ---- Atomic writes & special targets ----------------------------------------


def test_atomic_export_preserves_existing_file_on_write_failure(tmp_path, monkeypatch):
    s = _sample_store()
    dest = tmp_path / "backup.json"
    dest.write_text('{"keep": "existing backup"}\n', encoding="utf-8")

    # Simulate ENOSPC / I/O failure during os.replace
    def boom(_src, _dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="No space left"):
        export_file(s, "json", dest)

    # Original backup must be completely untouched, and no .tmp files left behind
    assert dest.read_text(encoding="utf-8") == '{"keep": "existing backup"}\n'
    assert [p.name for p in tmp_path.iterdir()] == ["backup.json"]


def test_atomic_export_preserves_existing_file_on_serialization_error(tmp_path):
    s = _sample_store()
    dest = tmp_path / "backup.unknownext"
    dest.write_text("precious\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="cannot tell format"):
        export_file(s, None, dest)

    assert dest.read_text(encoding="utf-8") == "precious\n"
    assert [p.name for p in tmp_path.iterdir()] == ["backup.unknownext"]


def test_atomic_export_preserves_permissions_and_follows_symlinks(tmp_path):
    s = _sample_store()
    real_target = tmp_path / "real_backup.json"
    real_target.write_text("old\n", encoding="utf-8")
    os.chmod(real_target, 0o640)

    link = tmp_path / "latest.json"
    link.symlink_to(real_target)

    export_file(s, "json", link)

    # Symlink must remain a symlink pointing to real_target
    assert link.is_symlink()
    assert link.resolve() == real_target.resolve()
    assert real_target.read_text(encoding="utf-8") == export_text(s, "json")
    assert stat.S_IMODE(real_target.stat().st_mode) == 0o640
    # No stray temp files left behind
    assert sorted(p.name for p in tmp_path.iterdir()) == ["latest.json", "real_backup.json"]


def test_export_to_dev_null_succeeds():
    s = _sample_store()
    export_file(s, "json", "/dev/null")


def test_write_text_atomic_to_directory_raises_is_a_directory(tmp_path):
    with pytest.raises(IsADirectoryError):
        write_text_atomic(tmp_path, "hello")


# ---- Tricky paths (spaces, quotes, Unicode, ~) in TUI & CLI -----------------


def test_tui_and_cli_export_import_tricky_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sub = tmp_path / "my folder" / "café 'quotes'"
    sub.mkdir(parents=True)
    out = sub / "export 日本 1.json"

    s = _sample_store()
    want = export_text(s, "json")

    # TUI :export with quoted path containing spaces, single quote, and Unicode
    async def _tui_exp(ui):
        await ui.cmd(f"export {shlex.quote(str(out))}")
        assert "exported to" in ui.status
        # Also test ~ expansion in TUI
        await ui.cmd("export ~/tilde_out.json")
        assert "exported to" in ui.status

    run_ui(s, _tui_exp)
    assert out.read_text(encoding="utf-8") == want
    assert (tmp_path / "tilde_out.json").read_text(encoding="utf-8") == want

    # TUI :import from quoted tricky path into fresh DB
    dst = Store.memory()

    async def _tui_imp(ui):
        await ui.cmd(f"import {shlex.quote(str(out))} --top")
        assert "imported 1 top-level node" in ui.status

    run_ui(dst, _tui_imp)
    assert [dst.index.get(i).name for i in dst.index.walk()] == ["Root Café #work", "Child Item"]

    # CLI export/import with ~ and tricky path
    src_db = tmp_path / "src.db"
    dst_db = tmp_path / "dst.db"
    _save_to_disk(s, src_db)
    cli_out = sub / "cli out 日本.json"
    assert cli_main(["export", str(src_db), str(cli_out)]) == 0
    assert cli_out.read_text(encoding="utf-8") == want
    assert cli_main(["import", str(dst_db), str(cli_out)]) == 0
    reopened = Store.open(dst_db)
    try:
        assert [reopened.index.get(i).name for i in reopened.index.walk()] == [
            "Root Café #work",
            "Child Item",
        ]
    finally:
        reopened.close()


# ---- Non-UTF-8, 0-byte, unknown ext, missing/unwritable paths ---------------


def test_import_non_utf8_binary_file_fails_cleanly_in_tui_and_cli(tmp_path, capsys):
    bad_json = tmp_path / "binary.json"
    bad_json.write_bytes(b"\xff\xfe\x00\x80\x81not valid utf8")

    # Direct import_file
    s = Store.memory()
    with pytest.raises(ValidationError, match="not valid UTF-8"):
        import_file(s, "json", bad_json)
    assert s.index.roots() == []

    # Unknown extension fails on guess_format BEFORE decoding binary bytes
    bad_bin = tmp_path / "photo.jpg"
    bad_bin.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    with pytest.raises(ValidationError, match="cannot tell format"):
        import_file(s, None, bad_bin)

    # TUI :import shows clean error in status bar (no crash)
    async def _tui_bad(ui):
        await ui.cmd(f"import {shlex.quote(str(bad_json))}")
        assert "not valid UTF-8" in ui.status
        await ui.cmd(f"import {shlex.quote(str(bad_bin))}")
        assert "cannot tell format" in ui.status

    run_ui(s, _tui_bad)
    assert s.index.roots() == []

    # CLI treenode import exits 1 with clean message (no traceback)
    db_path = tmp_path / "cli.db"
    rc = cli_main(["import", str(db_path), str(bad_json)])
    assert rc == 1
    assert "not valid UTF-8" in capsys.readouterr().err


def test_tui_and_cli_empty_file_and_bad_paths(tmp_path, capsys):
    empty_json = tmp_path / "empty.json"
    empty_json.write_text("", encoding="utf-8")
    missing_dir_out = tmp_path / "does_not_exist" / "out.json"
    s = _sample_store()

    async def _tui_errs(ui):
        # Empty path rejected cleanly
        await ui.cmd('export ""')
        assert "cannot be empty" in ui.status
        await ui.cmd('import ""')
        assert "cannot be empty" in ui.status
        # Unknown flag rejected cleanly
        await ui.cmd(f"export --bogus {shlex.quote(str(tmp_path / 'x.json'))}")
        assert "unknown option" in ui.status
        # Missing parent directory
        await ui.cmd(f"export {shlex.quote(str(missing_dir_out))}")
        assert ui.status  # error message shown, no crash
        # Directory target for export & import
        await ui.cmd(f"export json {shlex.quote(str(tmp_path))}")
        assert ui.status
        await ui.cmd(f"import json {shlex.quote(str(tmp_path))}")
        assert ui.status
        # 0-byte JSON file
        await ui.cmd(f"import {shlex.quote(str(empty_json))}")
        assert "invalid JSON" in ui.status

    run_ui(s, _tui_errs)

    # CLI on 0-byte JSON file and missing parent dir
    src_db = tmp_path / "src.db"
    _save_to_disk(s, src_db)
    assert cli_main(["export", str(src_db), str(missing_dir_out)]) == 1
    assert capsys.readouterr().err
    assert cli_main(["import", str(tmp_path / "dst.db"), str(empty_json)]) == 1
    assert "invalid JSON" in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses POSIX file permission bits")
def test_permissions_unwritable_dir_unreadable_file_and_readonly_db(tmp_path, capsys):
    s = _sample_store()
    src_db = tmp_path / "ro.db"
    _save_to_disk(s, src_db)

    # Read-only DB file (0444) can still be exported by CLI and TUI!
    os.chmod(src_db, 0o444)
    ro_out = tmp_path / "from_ro.json"
    try:
        assert cli_main(["export", str(src_db), str(ro_out)]) == 0
        assert json.loads(ro_out.read_text(encoding="utf-8"))["format"] == "treenode"
        ro_store = Store.open(src_db, readonly=True)
        try:
            ro_tui_out = tmp_path / "from_ro_tui.json"

            async def _ro_tui(ui):
                await ui.cmd(f"export {shlex.quote(str(ro_tui_out))}")
                assert "exported to" in ui.status

            run_ui(ro_store, _ro_tui)
            assert ro_tui_out.read_text(encoding="utf-8") == ro_out.read_text(encoding="utf-8")
        finally:
            ro_store.close()
    finally:
        os.chmod(src_db, 0o644)

    # Unwritable directory fails cleanly without crashing
    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    os.chmod(locked_dir, 0o500)
    try:
        assert cli_main(["export", str(src_db), str(locked_dir / "out.json")]) == 1
        assert capsys.readouterr().err
    finally:
        os.chmod(locked_dir, 0o700)

    # Unreadable import file fails cleanly
    secret = tmp_path / "unreadable.json"
    secret.write_text('{"format":"treenode","version":1,"nodes":[]}', encoding="utf-8")
    os.chmod(secret, 0o000)
    try:
        assert cli_main(["import", str(tmp_path / "dst.db"), str(secret)]) == 1
        assert capsys.readouterr().err
    finally:
        os.chmod(secret, 0o600)


# ---- Real subprocess CLI broken pipe & binary stdin -------------------------


def test_cli_export_stdout_broken_pipe_exits_cleanly(tmp_path):
    # Create a large enough DB so export exceeds the pipe buffer when reader closes early
    s = Store.memory()
    with s.action("fill") as tx:
        for i in range(400):
            ops._create_node(tx, f"Node {i}", None, None, 1, notes="x" * 300)
    db_path = tmp_path / "big.db"
    _save_to_disk(s, db_path)

    treenode_bin = str(Path(sys.executable).with_name("treenode"))
    proc = subprocess.Popen(
        [treenode_bin, "export", str(db_path), "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    # Read only the first 2 lines, then close stdout to trigger SIGPIPE / BrokenPipeError
    first = proc.stdout.readline()
    second = proc.stdout.readline()
    assert first.startswith(b"{") and b"format" in second
    proc.stdout.close()
    err = proc.stderr.read().decode("utf-8", errors="replace")
    rc = proc.wait(timeout=15)
    assert rc == 0, f"expected clean exit 0 on broken pipe, got {rc}: {err!r}"
    assert "BrokenPipeError" not in err and "Traceback" not in err, err


def test_cli_import_binary_stdin_fails_cleanly(tmp_path):
    db_path = tmp_path / "stdin.db"
    treenode_bin = str(Path(sys.executable).with_name("treenode"))
    res = subprocess.run(
        [treenode_bin, "import", str(db_path), "-"],
        input=b"\xff\xfe\x00\x80invalid utf8",
        capture_output=True,
        timeout=15,
    )
    assert res.returncode == 1
    err = res.stderr.decode("utf-8", errors="replace")
    assert "not valid UTF-8" in err
    assert "Traceback" not in err
