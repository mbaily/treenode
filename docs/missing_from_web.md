# Features Missing from the Web UI (Compared to the TUI)

Comparison of the Svelte 5 Web PWA (`frontend/src/`, `src/treenode/web/`) against the Textual TUI (`src/treenode/ui/`).

Sections 1–10 from the original gap audit have now been implemented in the Web UI (lettered bookmark jumps `'a`, child sorting, bulk selection/indent/outdent/tag/clone/subtree expand-collapse, missing-required `!` indicators, configurable inline `row_fields`, sibling above & type pickers, ancestor-type field promotion, tag rename/merge/live-filter/select, trash batch restore, undo history jump & clear, branch rename/pair-diff & snapshot-to-custom-branch, full-screen Markdown reader with TOC/links, rendered Markdown preview for `text` fields, interactive broken & ambiguous `[[wikilink]]` handling, JSON/OPML/Markdown/CSV/Text import & export, integrity check & repair, manual file backup, outline copy/paste, and spreadsheet insert-above/left, column width adjustment, and raw-formula CSV export).

---

## Remaining Keyboard / TUI-Native Features (Intentionally TUI-Centric)
- Full Vim modal keybindings (`j/k/h/l`, `gg/G`, `Ctrl+O`/`Tab` jump list, `V` visual range select, `:command` palette, custom `config.json` keybindings). (Web includes `/` and `⌘K` search focus, arrow-key search navigation, and `'<letter>` bookmark jumps.)
- `$EDITOR` integration (`E` notes in `$EDITOR`, `Ctrl+G` edit name + tags + notes + text fields together as one document).
- In-app searchable keybinding help screen (`F1` / `?`, writable to file).
