import json

from textual import events

from treenode.config import DEFAULTS, load_config
from treenode.ui.keymap import TREE_KEYS, Keymap, Match, key_token
from treenode.ui.screens.picker import fuzzy_score


def test_config_created_with_defaults(tmp_path):
    p = tmp_path / "c" / "config.json"
    cfg = load_config(p)
    assert json.loads(p.read_text()) == DEFAULTS
    assert cfg.data == DEFAULTS and cfg.warnings == []


def test_config_merge_and_warnings(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"undo_depth": "lots", "tree": {"show_tags": False, "bogus": 1},
                             "unknown": 2, "backup": 5, "editor": "nano",
                             "keybindings": {"tree.delete": ["x x"]}}))
    cfg = load_config(p)
    assert cfg["undo_depth"] == 1000
    assert cfg["tree"]["show_tags"] is False and cfg["tree"]["indent"] == 2
    assert cfg["backup"] == DEFAULTS["backup"]
    assert cfg.editor == "nano"
    assert cfg["keybindings"] == {"tree.delete": ["x x"]}
    assert len(cfg.warnings) == 4


def test_config_bool_not_accepted_for_int(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"undo_depth": True}))
    assert load_config(p)["undo_depth"] == 1000


def test_config_legacy_keys_ignored_silently(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"theme": "dark", "confirm_bulk_delete_over": 1}))
    cfg = load_config(p)
    assert cfg.warnings == []


def test_config_invalid_json(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{nope")
    cfg = load_config(p)
    assert cfg.data == DEFAULTS and "could not read" in cfg.warnings[0]


def test_editor_fallbacks(tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    monkeypatch.setenv("VISUAL", "")
    monkeypatch.setenv("EDITOR", "")
    assert load_config(p).editor == "vi"
    monkeypatch.setenv("EDITOR", "micro")
    assert load_config(p).editor == "micro"
    monkeypatch.setenv("VISUAL", "code -w")
    assert load_config(p).editor == "code -w"


def test_keymap_lookup():
    km = Keymap(TREE_KEYS)
    assert km.lookup(["j"]) == Match("cursor_down")
    assert km.lookup(["g"]) == "prefix"
    assert km.lookup(["g", "g"]) == Match("top")
    assert km.lookup(["m"]) == "prefix"
    assert km.lookup(["m", "a"]) == Match("set_mark", "a")
    assert km.lookup(["m", "1"]) is None
    assert km.lookup(["'", "Q"]) == Match("jump_mark", "Q")
    assert km.lookup(["Z"]) == "prefix"
    assert km.lookup(["@"]) is None


def test_keymap_overrides_scope():
    km = Keymap.build(TREE_KEYS, "tree", {"tree.delete": ["D"], "details.edit": ["x"],
                                          "undo": ["U"], "nonexistent": ["k"], "redo": "bad"})
    assert km.lookup(["D"]) == Match("delete")
    assert km.lookup(["d", "d"]) is None
    assert km.lookup(["d", "f"]) == Match("delete_field")
    assert km.lookup(["U"]) == Match("undo")
    assert km.lookup(["u"]) is None
    assert km.lookup(["ctrl+r"]) == Match("redo")   # invalid override ignored
    assert km.lookup(["x"]) == Match("cut")         # other screen's override ignored


def test_key_token():
    assert key_token(events.Key("J", "J")) == "J"
    assert key_token(events.Key("space", " ")) == "space"
    assert key_token(events.Key("ctrl+r", None)) == "ctrl+r"
    assert key_token(events.Key("greater_than_sign", ">")) == ">"


def test_fuzzy_score_prefers_tight_matches():
    assert fuzzy_score("xyz", "abc") is None
    a = fuzzy_score("inv", "Projects/Invoices")
    b = fuzzy_score("inv", "Projects/i n v")
    assert a is not None and b is not None and a > b
    assert fuzzy_score("p/i", "Projects/Invoices") is not None
    assert fuzzy_score("", "anything") is not None


def test_fuzzy_score_prefers_contiguous_basename_over_scattered_match():
    # Ancestor 'pencil case' contains c/e/l earlier, but 'cel' should align with
    # 'Celco' in the basename and easily beat a scattered match across words.
    good = fuzzy_score("cel", "Belongings/Red tube pencil case/Blue Celco knife")
    scattered = fuzzy_score(
        "cel",
        "Todos/Todos 2026-11-26/Non-prestored list of locations (only user data) for list_svelte5",
    )
    ancestor_only = fuzzy_score("cel", "Belongings/Red tube pencil case/Pilot Petit")
    assert good is not None and scattered is not None and ancestor_only is not None
    assert good > scattered
    assert good > ancestor_only
