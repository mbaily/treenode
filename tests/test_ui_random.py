"""Random but plausible UI sessions (intent sequences): no internal errors,
integrity check clean, index in sync with the database."""

import asyncio
import copy
import random

import pytest
from conftest import fuzz_seeds
from textual.keys import _character_to_key

from treenode import clipboard
from treenode.config import DEFAULTS, Config
from treenode.core import ops
from treenode.core.check import check
from treenode.core.index import NodeIndex
from treenode.core.store import Store
from treenode.ui.app import TreenodeApp

NAMES = ["alpha", "beta #x", "gamma #y/z", "[/]", "日本", "d e l t a"]
KINDS = ["string", "integer", "float", "currency", "date", "boolean", "enum", "url", "text", "node_link", "datetime"]
VALUES = ["12", "1.5", "3 USD", "2026-01-01", "yes", "https://x", "abc", "2026-01-01 10:00", ""]
CMDS = ["trash", "tags", "types", "undolist", "log", "log here", "searches", "bookmarks",
        "select #x", "select! name:a", "search #x", "filter #x", "filter sort:name", "unfilter",
        "sort name", "sort name desc", "clone", "clone shallow", "check", "check --repair",
        "expand", "collapse", "type Node", "new Node", "yank path", "hoist", "unhoist", "bookmark bm"]

def k(s):
    return [_character_to_key(c) for c in s]

def intents(rnd):
    name = rnd.choice(NAMES)
    return rnd.choice([
        ["o", *k(name), "enter"], ["O", *k(name), "enter"], ["a", *k(name), "enter"],
        ["i", "ctrl+u", *k(name), "enter"],
        ["e", "a", *k("f" + str(rnd.randint(0, 3))), "enter", *k(rnd.choice(KINDS)), "enter",
         *k(rnd.choice(VALUES)), "enter", "escape", "q"],
        ["e", "j", "j", "j", "j", "j", "j", "j", "j", "j", "enter", *k(rnd.choice(VALUES)), "enter", "q"],
        ["e", "G", "d", "d", "D", "y", "q"],
        ["e", "G", "P", "enter", "q"],
        ["e", "G", "f", "j", "j", "enter", "q", "q"],
        ["colon", *k(rnd.choice(CMDS)), "enter", "q"],
        ["g", "t", "a", *k("T" + str(rnd.randint(0, 5))), "enter", "q"],
        ["g", "t", "G", "e", "a", *k("tf" + str(rnd.randint(0, 3))), "enter",
         *k(rnd.choice(KINDS)), "enter", "q", "q", "q"],
        ["g", "t", "G", "e", "G", "enter", "q", "q", "q"],
        ["g", "t", "G", "d", "d", "y", "y", "q"],
        ["g", "t", "G", "greater_than_sign", "q"],
        ["g", "l", "s", "s", "a", "r", "enter", "q"],
        ["e", "L", "s", "a", "q", "q"],
        ["f", *k("#x"), "enter", "left", "h", "l", "escape"],
        ["v", "t", "T", "escape", "b", "escape", "q"],
        ["g", "b", "a", *k("br" + str(rnd.randint(0, 2))), "enter", "d", "q", "q"],
        ["g", "s", "a", "enter", "d", "q", "q"],
        ["g", "S", "a", "enter", "d", "q", "q"],
        ["S", "y", "i", *k("42"), "enter", "v", "j", "y", "l", "p", "d", "u", "ctrl+r", "q"],
        ["f1", "slash", *k("yank"), "enter", "n", "q"],
        ["V", "j", "d"], ["V", "j", "Y", "p"],
        ["ctrl+g"], ["g", "n"], ["c"], ["plus"],
        ["T", "enter"], ["T", *k("t"), "enter"],
        ["number_sign", *k("#" + rnd.choice(["x", "y", "z/w"])), "enter"],
        ["Y"], ["Y", "j", "p"], ["Y", "j", "P"], ["Y", "j", "g", "P"], ["d", "d"], ["x", "j", "j", "p"], ["x", "k", "P"], ["x", "j", "g", "P"],
        ["V", "j", "j", "V", "x", "G", "p"], ["space", "space", "d", "d"],
        ["M", "enter"], ["M", *k("top"), "enter"],
        ["space", "j", "space", "M", "s", "enter"], ["space", "j", "space", "M", "p", "enter", "q"],
        ["space", "k", "space", "M", "enter"],
        ["g", "plus", "up", "pageup", "enter"], ["g", "plus", "ctrl+o", "enter"],
        ["g", "plus", "ctrl+t", "down", "enter"], ["g", "plus", "ctrl+u", *k(name), "enter"], ["slash", *k("a"), "enter"], ["n"], ["N"],
        ["u"], ["u"], ["u"], ["ctrl+r"], ["ctrl+r"], ["J"], ["K"], ["greater_than_sign"],
        ["less_than_sign"], ["z", "a"], ["z", "R"], ["z", "M"], ["g", "h"], ["g", "u"],
        ["m", "a"], ["apostrophe", "a"], ["ctrl+o"], ["tab"], ["g", "p"], ["E"],
        ["j"], ["j"], ["k"], ["h"], ["l"], ["G"], ["g", "g"], ["asterisk"], ["escape"],
        ["ctrl+p", *k("a"), "enter"], ["colon", *k("trash"), "enter", "r", "R", "x", "y", "q"],
        ["colon", *k("tags"), "enter", "r", "ctrl+u", *k("#q"), "enter", "y", "q"],
    ])

async def run(seed, n):
    rnd = random.Random(seed)
    s = Store.memory()
    for w in ["A #x", "B", "C #y"]:
        p = ops.create_node(s, w)
        ops.create_node(s, w + " kid", p)
    def _ed(t: str) -> str | None:
        if "# ERROR:" in t:
            return None
        return t + " ed #e"

    app = TreenodeApp(s, Config(copy.deepcopy(DEFAULTS)), raise_errors=True,
                      editor_hook=_ed)
    app.url_opener = lambda u: None
    async with app.run_test(size=(90, 25)) as pilot:
        for i in range(n):
            if not app.is_running:
                break
            for key in intents(rnd):
                await pilot.press(key)
            await pilot.pause()
            # return to the tree between intents
            for _ in range(6):
                if type(app.screen).__name__ == "TreeScreen":
                    break
                await pilot.press("escape")
                await pilot.pause()
            if i % 10 == 0:
                issues = [x for x in check(s) if x.kind != "missing_required"]
                assert not issues, issues
                fresh = NodeIndex(s.conn)
                assert {j: (e.parent_id, e.position, e.name) for j, e in fresh.entries.items()} == \
                       {j: (e.parent_id, e.position, e.name) for j, e in s.index.entries.items()}
                evs = s.event_log(limit=50)
                assert [e["id"] for e in evs] == sorted((e["id"] for e in evs), reverse=True)
    return len(s.index.entries), len(s.undo_history())


async def run_readonly(seed, n, db_path):
    rnd = random.Random(seed)
    s0 = Store.open(db_path)
    for w in ["A #x", "B", "C #y"]:
        p = ops.create_node(s0, w)
        ops.create_node(s0, w + " kid", p)
    s0.close()
    s = Store.open(db_path, readonly=True)
    before = s.read("SELECT id, parent_id, position, name FROM node ORDER BY id")
    app = TreenodeApp(s, Config(copy.deepcopy(DEFAULTS)), raise_errors=True,
                      editor_hook=lambda t: None if "# ERROR:" in t else t + " ed")
    app.url_opener = lambda u: None
    try:
        async with app.run_test(size=(90, 25)) as pilot:
            for _ in range(n):
                if not app.is_running:
                    break
                for key in intents(rnd):
                    await pilot.press(key)
                await pilot.pause()
                for _ in range(6):
                    if type(app.screen).__name__ == "TreeScreen":
                        break
                    await pilot.press("escape")
                    await pilot.pause()
        assert s.read("SELECT id, parent_id, position, name FROM node ORDER BY id") == before
    finally:
        s.close()


@pytest.mark.parametrize("seed", fuzz_seeds([1000, 1001, 1002]))
def test_random_ui_session(seed, monkeypatch, tmp_path):
    monkeypatch.setattr(clipboard, "paste", lambda: "p1 #c\n  p2\n")
    monkeypatch.setattr(clipboard, "copy", lambda t: True)
    monkeypatch.chdir(tmp_path)
    nodes, groups = asyncio.run(run(seed, 40))
    # the 6 setup creates are always in the history (undone ones too, unless a
    # later edit discarded them); a session can legitimately end with few edits
    # (e.g. seed 141: an emptied hoist plus a filter that hides everything)
    assert groups >= 1


def test_random_ui_readonly_session(monkeypatch, tmp_path):
    monkeypatch.setattr(clipboard, "paste", lambda: "p1 #c\n")
    monkeypatch.setattr(clipboard, "copy", lambda t: True)
    monkeypatch.chdir(tmp_path)
    asyncio.run(run_readonly(2026, 30, tmp_path / "ro.db"))
