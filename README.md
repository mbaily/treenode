# treenode

A keyboard-driven terminal editor for arbitrary hierarchical trees of nodes,
built with [Textual](https://textual.textualize.io/). Everything is stored in
one self-contained SQLite file. See [SPEC.md](SPEC.md) for the full design.

```
./run.sh                                    # opens ./treenode.db (created if missing)
./run.sh path/to/file.db [--readonly]
uv run treenode path/to/file.db             # same, without the wrapper
uv run pytest                               # ~270 tests, a few minutes
```

## Features

- Arbitrary tree with ordered siblings, folding, hoisting, bookmarks, jump list
- Vim-style keys (`j/k/h/l`, `gg/G`, `/ ? n N`, `dd`, `x y p P`, `V`, `u`, `ctrl+r`, `:`)
- Selection: `space`, visual range `V`, subtree `*`, all `ga`, invert `gi`, or by query `:select`
- Bulk move (`x` then `p`/`P`, or `M` with a picker), bulk delete to trash, clone
- Persistent undo/redo (survives restarts; `:undolist`, `:undo clear`)
- Hashtags parsed from name, notes and text fields, plus manual and per-type tags
- Notes edited in `$EDITOR`; `ctrl+g` edits name, tags, notes and text fields together in `$EDITOR`
- Custom fields: string, text, integer, float, currency (per-value code), boolean,
  date, datetime, enum, url, node link — with required/default/min/max/regex/rollups
- Node types in their own tree with field inheritance and per-subtype overrides
- Incremental (substring) search everywhere; separate fuzzy path finder (`ctrl+p`)
- Query language for saved searches and selection: `#tag type:Invoice amount>100 under:Projects -#done`
- Import/export: JSON (full fidelity), OPML, Markdown, CSV, indented text; clipboard copy/paste
- Trash with restore/purge, tag browser with rename/merge, integrity check & repair,
  automatic backup on start

## Keys (tree)

Press `F1` in any screen for its keys, or `:` for the command palette.
Keys are rebindable in `~/.config/treenode/config.json`:

```json
{ "keybindings": { "tree.delete": ["d d", "delete"] } }
```

## Layout

```
src/treenode/
  core/   store (undo log), index, ops, fields, types, tags, query, rollup, check
  db/     schema & connection          io/  importers/exporters
  ui/     app, keymap, widgets, screens/
```
`core` never imports `ui`; every mutation goes through `core/ops.py` so it is undoable.
