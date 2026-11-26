# Features Missing from the Web UI (Compared to the TUI)

Comparison of the current Web UI (`src/treenode/web/`) against the Textual TUI (`src/treenode/ui/`).

---

## 1. Bookmarks & Saved Searches
- **Quick single-letter bookmark jumps** (`m<letter>`, `'<letter>`): Web has `/bookmarks` (create/rename/reorder/delete bookmarks, jump/show-in-tree/hoist, plus save/run/select/edit/delete saved searches), but no single-key letter jump shortcuts.

## 2. Tree Navigation & Manipulation
- **Sorting children** (`:sort name|type|created|modified|FIELD [desc]`): no way to sort a node's children.
- **Bulk selection helpers**:
  - Select subtree (`*`), select all visible (`ga`), invert selection (`gi`), replace selection with query (`:select!`) — Web only has individual checkboxes, `select by query` (additive), and `Clear`.
  - Bulk **tag** (`#` with `+tag`/`-tag` on multi-selection) — only single-node tag editing exists in Web.
  - Bulk **clone** (deep or shallow `:clone shallow`) — Web only supports deep-cloning a single node from Details.
  - Bulk **indent / outdent** — Web only has bulk shift up/down and move-under picker.
- **Expand / collapse single subtree** (`:expand`, `:collapse`): Web only has *Expand all* / *Collapse all* (scoped to the hoisted subtree when zoomed in).
- **Row-level indicators & config**:
  - Missing-required-field `!` indicator on tree rows.
  - Configurable inline `row_fields` displayed on tree rows.
- **Create sibling above** (`O`) or **choose type on creation** (`:new TYPE`) from the tree/details quick-add forms (the backend `POST /node/new` accepts `where=before` and `type_id`, but the HTML forms don't expose them).

## 3. Types & Field Definitions
- **Promote ad-hoc field to an ancestor type** (`P` in Details): Web's *promote to type* always promotes to the node's immediate type without letting you choose an ancestor type in the inheritance chain.

## 4. Tag Management
- **Rename / merge tags** (`r` in Tag Browser, `rename_tag`): Web `/tags` only lists tags and clicks through to search; it cannot rename or merge a tag across all nodes and types.
- **Select all nodes with a tag** (`s` in Tag Browser) or **live-filter the tag list** (`/`).

## 5. Trash
- **Restore whole deletion batch** (`R` in Trash, `restore_batch`): Web displays `[batch]` numbers in `/trash`, but only has per-item *Restore*, *Purge*, and *Empty trash*.

## 6. Undo / Redo History
- **Jump to a specific point in history** (`Enter` in Undo History, `undo_to(group_id)`): Web `/history` is read-only display only (toolbar has single-step Undo/Redo).
- **Clear undo history** (`C` in Undo History / `:undo clear`).

## 7. Branches & Snapshots
- **Rename a branch** (`r` in Branches): backend route `POST /node/{id}/branch/{bid}/rename` exists in `app.py`, but there is no rename form/button in `details.html`.
- **Custom branch name when restoring a node snapshot to a branch**: Web's *To branch* button uses an auto-generated branch name instead of prompting for a custom name (backend `branch_name` param exists).
- **Pick arbitrary pair of branches to diff** (`d` on `main` when 3+ branches exist): Web automatically diffs against `main` (or the active branch) without a branch-pair picker.

## 8. Markdown & Wiki Links
- **Full-screen Markdown viewer** with **Table of Contents (TOC)** toggle (`t`) and dedicated link picker (`f`).
- **Rendered Markdown preview for multi-line `text` fields** (`v` on a `text` field in Details): Web only renders Markdown preview for `notes`, not for `text`-kind custom fields (which only show a `<textarea>`).
- **Create missing node from a broken `[[wikilink]]`** (clicking/following a broken wikilink in TUI offers to create the target node).
- **Disambiguation picker for ambiguous `[[wikilink]]`s**: Web shows a hover tooltip listing matching paths rather than a clickable chooser.

## 9. Import, Export & Database Maintenance
- **Import / Export** (`:import` / `:export` for JSON, OPML, Markdown, CSV, indented plain text): Web only has CSV import/export for *spreadsheets*, not for the node tree.
- **Integrity check & repair UI** (`:check`, `:check --repair`, `CheckScreen`): no Web screen to run `check()`, inspect issues, or trigger `repair()`.
- **Manual file backup** (`:backup` creating `.bak-YYYYmmdd-HHMMSS`): not exposed in Web.
- **Copy path / name / subtree text** (`:yank path|name`, `y`, `gp` paste outline text from clipboard).

## 10. Spreadsheet Differences
- **Column width adjustment** (`>`/`+`, `<`/`_`, `ga` auto-fit persisted in `col_widths`): Web auto-sizes columns via CSS without manual resize/persist controls.
- **Insert row above / insert column left**: Web toolbar only has *+ Row* (below) and *+ Col* (right).
- **Export raw formulas CSV toggle**: backend `/node/{id}/sheet/{did}/csv?raw=1` exists, but the Web *Export CSV* link only exports evaluated values.

## 11. Keyboard / TUI-Native Features (Intentionally TUI-Centric)
- Vim modal keybindings (`j/k/h/l`, `gg/G`, `Ctrl+O`/`Tab` jump list, `V` visual range select, `:command` palette, custom `config.json` keybindings).
- `$EDITOR` integration (`E` notes in `$EDITOR`, `Ctrl+G` edit name + tags + notes + text fields together as one document).
- In-app keybinding help screen (`F1` / `?`, searchable, writable to file).
