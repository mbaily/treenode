# treenode TUI — User Guide

treenode is a keyboard-driven terminal editor for trees of nodes. Each node
has a name, optional notes, tags, a type, and typed fields. Everything lives in
a single SQLite file. This guide covers every key, command and screen in the
terminal app (TUI). The web app is described in the [README](../README.md).

Press `F1` on any screen to list its keys. On the tree screen the list also
includes the commands and the query syntax.

---

## Contents

1. [Starting treenode](#1-starting-treenode)
2. [Screen layout](#2-screen-layout)
3. [How keys work](#3-how-keys-work)
4. [The tree screen](#4-the-tree-screen)
   - [Navigation](#41-navigation)
   - [Searching and finding](#42-searching-and-finding)
   - [Live tree filter](#43-live-tree-filter)
   - [Adding and editing nodes](#44-adding-and-editing-nodes)
   - [Selection](#45-selection)
   - [Delete, cut, copy, paste, move](#46-delete-cut-copy-paste-move)
   - [Folding and hoisting](#47-folding-and-hoisting)
   - [Bookmarks and the jump list](#48-bookmarks-and-the-jump-list)
   - [Undo and redo](#49-undo-and-redo)
   - [Opening other screens](#410-opening-other-screens)
   - [What a tree row shows](#411-what-a-tree-row-shows)
5. [Command palette (`:` commands)](#5-command-palette--commands)
6. [Query language](#6-query-language)
7. [Tags](#7-tags)
8. [Node types and fields](#8-node-types-and-fields)
9. [Details screen](#9-details-screen)
10. [Editing a whole node in `$EDITOR` (`ctrl+g`)](#10-editing-a-whole-node-in-editor-ctrlg)
11. [Markdown viewer and wiki links](#11-markdown-viewer-and-wiki-links)
12. [Spreadsheets](#12-spreadsheets)
13. [Branches and snapshots](#13-branches-and-snapshots)
14. [List screens](#14-list-screens)
    - [Batch Planner](#149-batch-planner)
    - [Favourite lists and pinned searches](#1410-favourite-lists-and-pinned-searches)
    - [Replica history and read-only servers](#1411-replica-history-and-read-only-servers)
    - [Voice readouts](#1412-voice-readouts)
15. [Pickers](#15-pickers)
16. [Import, export and clipboard](#16-import-export-and-clipboard)
17. [Integrity check, backups and safety](#17-integrity-check-backups-and-safety)
18. [Working with others at the same time](#18-working-with-others-at-the-same-time)
19. [Configuration](#19-configuration)
20. [Recipe: a todo list](#20-recipe-a-todo-list)

---

## 1. Starting treenode

```bash
./run.sh                        # opens ./treenode.db (created if missing)
./run.sh path/to/file.db        # open or create a specific database
./run.sh file.db --readonly     # open read-only (the file must exist)
./run_my_lists.sh               # opens /encrypted/web_apps_data/treenode_tui/my_lists.db
uv run treenode file.db         # the same, without the wrapper script
treenode --version
```

- **Automatic backup on start.** When an existing database is opened for
  writing, treenode first copies it to `FILE.db.bak-YYYYmmdd-HHMMSS` next to the
  original. It keeps the newest 5 copies; set `backup.enabled` and `backup.keep`
  in the config to change this.
- **Read-only mode** (`--readonly`) blocks every change. The status bar shows
  `[RO]`. You can still fold and unfold, but fold state lasts only for that
  session.
- **Quit** with `Z Z` or `:q`.

## 2. Screen layout

Every screen has three parts:

| Area | Contents |
|------|----------|
| **Title line** (top) | The screen name plus a short key hint. On the tree it shows the database file name, the hoisted path (`⌂ A / B`), or the active filter (`[filter: … — N match(es)]`). |
| **Body** | The tree, a list, a grid, or the Markdown document. |
| **Prompt / status line** (bottom) | Prompts appear here, like vim's command line. Status messages and errors appear here too. The right side shows `-- VISUAL --`, the clipboard register (e.g. `cut: 3`), `N selected`, `[RO]`, and the file name. |

- **Prompts:** type your answer and press `Enter`. `Esc` cancels. Some prompts
  autocomplete the last word (for example, tag names); press `→` to accept
  the suggestion.
- **Query completion** works in the live tree filter, query prompts and the
  arguments to `:search`, `:filter`, `:select`, `:select!`, `:grep` and `:tags`.
  Press `Tab` after a partial term such as `#sho`, `under:Work` or `sort:-mod`.
  Press it again to cycle through matches, or `Shift+Tab` to cycle backwards.
  Completion preserves the other terms, including negation and parentheses.
- **Confirmations** end in `[y/N]`. Press `y` to confirm; any other key cancels.
- **Mouse:** clicking a row moves the cursor, and double-clicking a list row
  does the same as `Enter`. In spreadsheets, clicking selects a cell.

## 3. How keys work

Keys follow vim conventions:

- **Sequences:** `g g` means press `g` and then `g`. While a sequence is
  incomplete, the status line shows the keys typed so far (for example `g …`).
- **`<letter>`** stands for any single letter. For example, `m a` sets mark `a`.
- **Case matters:** `o` and `O` do different things, as do `j` and `J`.
- **Rebinding:** every key can be rebound in the config file. See
  [Configuration](#19-configuration).

Most list screens share these keys:

| Key | Action |
|-----|--------|
| `j` / `↓`, `k` / `↑` | cursor down / up |
| `g g` / `Home`, `G` / `End` | first / last row |
| `ctrl+d`, `ctrl+u` | half page down / up |
| `PageDown` / `ctrl+f`, `PageUp` / `ctrl+b` | page down / up |
| `q` / `Esc` | close the screen and go back |
| `F1` | help for this screen |

---

## 4. The tree screen

The main screen shows your node tree. It is the only screen that never closes.

### 4.1 Navigation

| Key | Action |
|-----|--------|
| `j` / `↓` | cursor down |
| `k` / `↑` | cursor up |
| `h` | go to the parent (nothing is collapsed) |
| `←` | collapse the node; if it is already collapsed, go to its parent |
| `l` / `→` | expand the node; if it is already expanded, go to its first child |
| `g g` / `Home` | top |
| `G` / `End` | bottom |
| `ctrl+d` / `ctrl+u` | half page down / up |
| `PageDown` / `ctrl+f` | page down |
| `PageUp` / `ctrl+b` | page up |

### 4.2 Searching and finding

| Key | Action |
|-----|--------|
| `/` | **Incremental name search forward.** The cursor jumps to the first match as you type. `Enter` keeps the match; `Esc` returns to where you started. The search is a case-insensitive substring match, and it stays inside the hoisted subtree. |
| `?` | Incremental name search backward. |
| `n` / `N` | Next / previous match of the last search. |
| `ctrl+p` | **Fuzzy path finder.** Opens a picker over every node, matching full paths such as `Projects/Home/Roof`. Inside the picker, `ctrl+f` switches between fuzzy-path and name-contains matching. |

For structured searches (by tag, field, type and so on), use `:search`, `:select`
and `f` with the [query language](#6-query-language).

### 4.3 Live tree filter

| Key / command | Action |
|---------------|--------|
| `f` | Prompts `Filter tree (blank to clear):` and re-filters the tree as you type. The prompt starts with the current filter. `Enter` applies it; `Esc` restores the previous filter. |
| `g o` | Toggle the `completed=false` filter. Press it again to show the full tree. |
| `g O` | Show `completed=false` matches in a flat results list. |
| `:filter QUERY` | Apply a filter directly. `:filter` with no query clears it. |
| `:unfilter` | Clear the filter. |
| `Esc` | Clears the filter once there is no visual mode or selection left to clear. |

- **Without `sort:`:** the tree keeps its hierarchy. Matching nodes are shown
  normally, and their ancestors are shown **dimmed** for context. Folds are
  ignored, so every match is visible.
- **With `sort:`** (e.g. `#work sort:due`): matches are shown as a flat sorted
  list, and each row shows its parent path in brackets.
- The title shows the query and the match count (` · sorted` when sorted).
- If you jump to a node that is hidden by the filter (via a bookmark or a search
  result), the filter is cleared automatically.
- The filter is re-run after every change, including changes from other
  sessions.

### 4.4 Adding and editing nodes

| Key | Action |
|-----|--------|
| `o` | Add a sibling **below** the cursor. You are prompted for the name. |
| `O` | Add a sibling **above** the cursor. |
| `a` | Add a **child** of the cursor node, as its last child. The parent is expanded. |
| `A` | Add a child after picking its **type**. |
| `+` | **Fill series.** Add a sibling just below that continues the name's pattern, like a spreadsheet fill. See [Fill series](#fill-series) below. |
| `g +` | **Fill with a preview:** step the value, jump to today, catch up to today, add several, or type the name. |
| `i` / `Enter` | **Rename** the node. The prompt starts with the current name. |
| `e` | Open the [details screen](#9-details-screen). |
| `g d` | **Follow a node link** from the highlighted node. If it has several filled `node_link` fields, pick one by field name and target path. Use `ctrl+o` to jump back. |
| `c` | **Toggle the checkbox** on the node. If the node has several checkbox fields, pick one. Checkboxes cycle ☐ → ☑, then → ☒ cancelled when that field allows it, then back to ☐. |
| `S` | Open the node's [spreadsheet](#12-spreadsheets). If it has none, treenode offers to add a `Sheet` field. If it has several, pick one. |
| `v` | View the node's notes as rendered [Markdown](#11-markdown-viewer-and-wiki-links). |
| `E` | Edit the node's notes in `$EDITOR`. |
| `ctrl+g` | Edit the name, manual tags, notes and text fields together in `$EDITOR`. See [section 10](#10-editing-a-whole-node-in-editor-ctrlg). |
| `g n` | Edit the names and notes of the whole subtree as one document in `$EDITOR`. See [section 10](#subtree-notes-as-one-document-g-n-web-node-page--subtree-notes). |
| `T` | **Change the type** of the selection, or of the cursor node if nothing is selected. |
| `#` | **Edit manual tags.** For a single node, the prompt starts with its current manual tags; edit the list (e.g. `#home #errand`). With several nodes selected, type `+tag` or `tag` to add and `-tag` to remove, e.g. `+urgent -someday`. Tag names autocomplete. |
| `d f` | **Delete an ad-hoc field** from every selected node. Pick the field from a list that shows how many of the selected nodes have it. |

- The new node's type follows its parent type's
  ["New children are"](#82-the-type-editor) setting. `A` and `:new` let you
  choose the type explicitly instead.
- On an empty tree (or an empty hoisted node), `o`, `O` and `a` all prompt
  `New node:`.
- An empty name, or `Esc`, cancels.

#### Fill series

`+` (or `:fill`) works on the selection, or on the cursor node if nothing is
selected. It adds **one** new sibling just below the last selected node.
The new name copies the last node's name, with its rightmost pattern moved
one step on. The new node also gets the last node's type and manual tags.
Notes, fields and children are not copied.

| Pattern | Example | Next |
|---------|---------|------|
| ISO date | `Todos 2026-11-28` | `Todos 2026-11-29` |
| ISO week | `Sprint 2026-W52` | `Sprint 2026-W53` |
| Quarter | `Q4 2026`, `2026-Q4`, `Q4` | `Q1 2027`, `2027-Q1`, `Q1` |
| Month name | `Nov`, `November 2026` | `Dec`, `December 2026` |
| Weekday name | `Mon`, `Friday` | `Tue`, `Saturday` |
| Time | `09:30` | `10:30` |
| Number | `Week 9`, `Ch 09`, `v1.2` | `Week 10`, `Ch 10`, `v1.3` |

- Names keep their case and leading zeros.
- Select two or more nodes to set the step yourself. The step comes from
  the last two: `Week 1`, `Week 3` gives `Week 5`, and `2026-11-28`,
  `2026-12-05` gives `2026-12-12`. Two dates on the same day of the month
  step by months, e.g. `2026-01-31`, `2026-03-31` gives `2026-05-31`.
- If no pattern is found, nothing changes and a message says so.

**Fill with a preview (`g +`, or `:fill preview`; web: the Fill… button in
the selection bar, or `g +`).** Shows the name fill would add and lets you
change it before adding, e.g. after missing a few days of a daily note:

| Key (TUI) | Web | Effect |
|-----------|-----|--------|
| `↑` / `↓` | `+` / `−`, `↑` / `↓` | step the value later / earlier (by the series' step) |
| `ctrl+t` | Today | the date, week, month, quarter or weekday of today (then `↑`/`↓` from there) |
| `ctrl+o` | Up to today | every missing one up to and including today (`2026-11-26` … `2026-11-30`) |
| `pgup` / `pgdn` | × count | add several in a row |
| `ctrl+n` | Next | back to the plain next value |
| type | type | add exactly the name you typed |

`Enter` (or Add) adds them all as one undo step, each with the last node's type
and manual tags; `Esc` cancels. Today and Up to today need a date, week, month,
quarter or weekday in the name. At most 400 nodes per fill.

### 4.5 Selection

Most commands act on the **selection** if there is one, and on the cursor node
otherwise. Selected rows are marked in the tree, and the status bar shows
`N selected`.

| Key | Action |
|-----|--------|
| `space` | Toggle the cursor node in or out of the selection, then move down. |
| `V` | **Visual range mode.** The selection is the range from where you pressed `V` to the cursor, added to whatever was already selected. Press `V` again or `Esc` to leave visual mode. In visual mode, a single `d` deletes. |
| `*` | Select the cursor node and its whole subtree. |
| `g a` | Select every visible row. |
| `g i` | Invert the selection over the visible rows. |
| `g L` | Open the **Add node link** screen for exactly two selected nodes. The first selected node is the source. |
| `Esc` | Leaves visual mode first. On the next press it clears the selection, and after that it clears the tree filter. |
| `:select QUERY` | Add the nodes matching a query to the selection. |
| `:select! QUERY` | Replace the selection with the nodes matching a query. |

On **Add node link**, type the field name and press `Tab` to focus the node pair.
Press `s` to swap the nodes, `p` to toggle full paths, or `b` to toggle
**Bidirectional**. You can also use the checkbox. Press `Enter` to add the link.
With **Bidirectional** enabled, `Related` on the source points to the target,
and `Related_back` on the target points to the source. One `u` undoes both links.

The selection also lasts across screens. You can select nodes from search
results, the Tags browser or saved searches, then come back to the tree and act
on them.

### 4.6 Delete, cut, copy, paste, move

| Key | Action |
|-----|--------|
| `d d` | **Delete to trash.** Moves the cursor node (or selection) and its subtree to the trash immediately, with no confirmation. Deleted nodes can be pasted back with `p` / `P` / `g P`, undone with `u`, or restored from `:trash`. |
| `x` | **Cut** the nodes for a move. They stay where they are until you paste. |
| `Y` | **Yank (copy).** Remembers the subtrees so `p`/`P`/`g P` can clone them. It also copies them to the system clipboard as indented text. |
| `p` | **Paste as siblings below** the cursor node. What paste does depends on the last register action: after cut it **moves** the nodes, after yank it **clones** them, and after delete it **restores** them from the trash. |
| `P` | Paste as siblings **above** the cursor node. |
| `g P` | Paste as **children** of the cursor node. |
| `g p` | **Paste clipboard text as nodes** under the cursor. Indented text becomes a hierarchy, one node per line, with 2 spaces or a tab per level. |
| `M` | **Move to…** Pick the new parent from a list, or choose `(top level)`. With exactly **two** nodes selected, `M` asks instead: *Move A ⇄ into B*, where A is the one you selected first; `s` (or Tab) swaps them, `Enter` moves A in as B's last child, `p` opens the picker to move both, `Esc` cancels. |
| `J` / `K` | Move the nodes down / up among their siblings. |
| `>` | **Indent:** make the nodes children of the sibling above them. |
| `<` | **Outdent:** move the nodes up one level, to just after their old parent. |
| `:clone` | Clone the cursor node or selection, with their subtrees, as siblings right after the last one. |
| `:clone shallow` | Clone without children. |
| `:sort KEY [desc]` | Sort the children of the cursor node. If the cursor node has no children, its siblings are sorted instead. `KEY` is `name`, `type`, `created`, `modified`, or any field name. |

When the selection includes both a node and its descendants, only the topmost
nodes are moved, copied or deleted, and their subtrees go with them.

### 4.7 Folding and hoisting

| Key / command | Action |
|---------------|--------|
| `z a` | toggle the fold on the cursor node |
| `z o` / `z c` | open / close the fold |
| `z R` | open every fold in the tree (or in the hoisted subtree) |
| `z M` | close every fold; the cursor moves to the top-level ancestor of where it was |
| `:expand` / `:collapse` | open / close every fold under the cursor node |
| `g h` / `:hoist` | **Hoist** (zoom into) the cursor node, so that only its children are shown. The title shows `⌂ path`. |
| `g u` | Un-hoist one level. |
| `:unhoist` | Remove all hoisting. |

- Fold state is saved in the database, so it survives restarts.
- While a node is hoisted, searches, `:select`, the filter, `ctrl+p` and
  `:export` without `--subtree` are limited to the hoisted subtree.

### 4.8 Bookmarks and the jump list

| Key / command | Action |
|---------------|--------|
| `m <letter>` | Set mark `<letter>` on the cursor node. |
| `' <letter>` or `` ` <letter>`` | Jump to the mark. |
| `:bookmark NAME` | Bookmark the cursor node under a name. |
| `:bookmarks` | Open the [Bookmarks screen](#143-bookmarks). |
| `ctrl+o` | **Jump back** to where you were before the last jump. |
| `tab` | **Jump forward.** |

Searches, marks, `ctrl+p`, search results and links all record jumps. The jump
list holds the last 100 positions.

### 4.9 Undo and redo

| Key / command | Action |
|---------------|--------|
| `u` | Undo. The status line shows what was undone. |
| `ctrl+r` | Redo. |
| `:undolist` | Open the [Undo history](#146-undo-history) screen. |
| `:log [here]` / `g l` | Open the append-only **event log** for this database file. `:log here` (or `L` on Details) filters to the current node. On replicas, `R` switches between local and server history. |
| `:undo clear` | Clear all undo history (asks to confirm). |

- Undo is **persistent**: it survives restarts.
- Undo is **per session**: it undoes only your own actions. If someone else (in
  another terminal or a browser) has changed the same thing since, the undo is
  refused with a message.
- Each command is one undo step, even when it is a bulk move, an import, or a
  `ctrl+g` edit.
- Undo and redo also work on most other screens.
- The history keeps up to `undo_depth` steps (default 1000).

### 4.10 Opening other screens

| Key / command | Screen |
|---------------|--------|
| `:` | [Command palette](#5-command-palette--commands) |
| `e` | [Details](#9-details-screen) |
| `v` | [Markdown viewer](#11-markdown-viewer-and-wiki-links) |
| `S` / `:sheet` | [Spreadsheet](#12-spreadsheets) |
| `g t` / `:types` | [Type tree](#81-the-type-tree) |
| `g b` / `:branches` | [Node branches](#131-node-branches) |
| `g s` / `:snapshots` | [Node snapshots](#132-node-snapshots) |
| `g S` / `:dbsnapshots` | [Database snapshots](#133-database-snapshots) |
| `:trash` | [Trash](#141-trash) |
| `:tags [QUERY]` | [Tags browser](#142-tags-browser) |
| `:bookmarks` | [Bookmarks](#143-bookmarks) |
| `:searches` | [Saved searches](#144-saved-searches) |
| `g f` / `:favourites` | Hoist a favourite list |
| `g F` / `:pinned` | Open a pinned search |
| `g r` / `:planner [PROFILE]` | [Batch Planner](#149-batch-planner) |
| `:search QUERY` | [Search results](#145-search-results) |
| `:undolist` | [Undo history](#146-undo-history) |
| `:check` | [Integrity check](#147-integrity-check) |
| `F1` / `:help` | [Help](#148-help) |
| `Z Z` / `:q` | quit |

### 4.11 What a tree row shows

From left to right:

1. **Checkboxes**, one per checkbox field: ☐ unchecked, ☑ checked (green),
   ☒ cancelled (red). Names stay aligned even when siblings have different
   numbers of boxes.
2. The **type icon**, drawn in the type's colour.
3. The **node name**.
4. `[⎇ branch]` if a branch other than `main` is active on the node.
5. **Tags**: manual tags and type default tags, dimmed (`show_tags` in the
   config).
6. **Row fields** (`tree.row_fields` in the config), for example
   `due=2026-12-01`.
7. A red **`!`** if a required field has no value.

---

## 5. Command palette (`:` commands)

Press `:` to open the palette. Type a command and its arguments, then press
`Enter`.

- The list narrows as you type: commands starting with what you typed come
  first, then commands containing it.
- `↑` / `↓` (or `ctrl+n` / `ctrl+p`) highlight a command. `Tab` completes the
  highlighted command name and keeps the arguments you typed.
- `Enter` runs the line as typed. If you moved to a different command, or the
  first word is not a known command, the highlighted command runs instead,
  with your arguments.
- Arguments follow shell quoting rules, so `:bookmark "My list"` works.

| Command | What it does |
|---------|--------------|
| `:q` | Quit. |
| `:new [TYPE]` | Add a child of the given type under the cursor node (a picker opens if `TYPE` is omitted), then prompt for its name. |
| `:type [NAME]` | Set the type of the selection or cursor node; a picker opens without `NAME`. |
| `:types` | Open the type tree. |
| `:tags [QUERY]` | Open the Tags browser, optionally limited to nodes matching `QUERY`. |
| `:trash` | Open the Trash. |
| `:bookmarks` | Open Bookmarks. |
| `:bookmark [NAME]` | Bookmark the cursor node. |
| `:searches` | Open Saved searches. |
| `:pinned` | Pick a pinned search and use its List or Tree view. |
| `:favourite [on\|off]` | Star or unstar the cursor node. |
| `:favourites` | Pick a starred node and open its children. |
| `:planner [PROFILE]` | Plan tagged tasks, optionally opening a profile by name. |
| `:voices` | Manage voice readouts. Press Enter to preview spoken text or `f` to list matching nodes. |
| `:sync [full \| auto [on\|off] \| status]` | Sync a replica, request a full pull, control automatic sync or check status. |
| `:conflicts` | Inspect edits that could not be applied on the server. |
| `:search QUERY` | Run a query and show the results. |
| `:search save NAME QUERY` | Save a query under `NAME`. The query is checked first, and it may be wrapped in quotes. |
| `:filter [QUERY]` | Apply the live tree filter (blank clears it). |
| `:unfilter` | Clear the tree filter. |
| `:select QUERY` | Add the matches to the selection. |
| `:select! QUERY` | Replace the selection with the matches. |
| `:field` | List the ad-hoc fields on the selection, with counts. |
| `:field add NAME KIND [VALUE]` | Add an ad-hoc field (with an optional value) to every target node. Nodes that already have the field are skipped. |
| `:field delete [NAME]` | Delete an ad-hoc field from the targets; a picker opens without `NAME`. `del` and `rm` also work. |
| `:sheet` | Open (or add) a spreadsheet on the cursor node. |
| `:branch [NAME]` | Without `NAME`, open Branches. With `NAME`, create a branch of the cursor node and switch to it. |
| `:branches` | Open Branches for the cursor node. |
| `:snapshot [LABEL]` | Snapshot the cursor node and its subtree. Without a label, a timestamp is used. |
| `:snapshots` | Open Snapshots for the cursor node. |
| `:dbsnapshot [LABEL]` | Take a snapshot of the whole database. |
| `:dbsnapshots` | Open Database snapshots. |
| `:sort name\|type\|created\|modified\|FIELD [desc]` | Sort the children of the cursor node. |
| `:clone [shallow]` | Clone the cursor node or selection as siblings; `shallow` leaves out children. |
| `:fill` | [Fill series](#fill-series): add a sibling below that continues the name's pattern (same as `+`). `:fill preview` is `g +`. |
| `:yank path\|name` | Copy the cursor node's path (the default) or its name to the clipboard. |
| `:hoist` / `:unhoist` | Hoist the cursor node / remove all hoisting. |
| `:undo clear` | Clear the undo history. |
| `:undolist` | Open the Undo history. |
| `:log [here]` | Open the append-only cross-session event log (`here` filters to the cursor node). |
| `:import [FMT] PATH [--child\|--below\|--above\|--top] [--merge] [--merge-key FIELD]` | Import a file as children (`--child`, default), siblings (`--below`/`--above`), or at top level (`--top`). `--merge` / `--merge-key` does a non-destructive upsert for JSON/JSONL. |
| `:export [FMT] PATH [--subtree]` | Export the whole tree (or the hoisted subtree), or only the selection / cursor subtrees with `--subtree`. |
| `:check [--repair]` | Run the integrity check. `--repair` fixes what it can first. |
| `:backup` | Back up the database file now. |
| `:expand` / `:collapse` | Open / close every fold under the cursor node. |
| `:help` | Key help. |

The `KIND` values for `:field add` are listed in
[Field kinds](#83-field-kinds). The `FMT` values for import and export are listed
in [Import, export and clipboard](#16-import-export-and-clipboard).

---

## 6. Query language

The same query language is used by `:search`, `:select`, `:filter` / `f`,
`:tags QUERY`, saved searches, and the Tags browser filter. A leading `?` is
ignored, so you can paste queries copied from the web app's search box.

### Combining terms

| Syntax | Meaning |
|--------|---------|
| `a b` | Terms separated by spaces must **all** match (an implicit AND). |
| `a OR b` | Either term matches. |
| `a AND b` | Both terms match (the same as a space). |
| `NOT a`, `-a`, `-(…)` | Negation. |
| `( … )` | Grouping. Precedence, from highest: NOT/`-`, AND, OR. |

`OR`, `AND` and `NOT` must be **uppercase**. In lowercase they are ordinary
words to search for in names.

### Terms

| Syntax | Matches |
|--------|---------|
| `word` | Nodes whose name contains `word` (case-insensitive). Use `"two words"` for a phrase. |
| `#tag` | Nodes that have this exact tag. |
| `#a/*` | The tag `a` and all its subtags (`#a/b`, `#a/b/c` …). |
| `#*` | Nodes that have any tag. |
| `#*sub*`, `#a?c` | Tag wildcard patterns: `*` matches any run of characters, `?` matches one character. |
| `type:Name` | Nodes of the type `Name` **or any of its subtypes**. Quote names with spaces: `type:"Todo list"`. |
| `name:text` | The name contains `text`. |
| `notes:text` | The notes contain `text`. |
| `under:Path` | Nodes inside the subtree at `Path`, given as a path or a node name. |
| `has:field` | The field has a value set explicitly. |
| `defined:field` | The field exists on the node's type or on the node itself, whether set or not. |
| `has:notes`, `has:children`, `has:tag` / `has:tags` | Built-in presence checks. |
| `is:tagged`, `is:leaf`, `is:root`, `is:bookmarked`, `is:trashed` | Built-in state flags. |
| `field=value` | Field comparison. The operators are `=`, `!=`, `<`, `<=`, `>`, `>=`, and `~` (contains). |
| `created`, `modified`, `depth` | Built-in metadata you can compare, e.g. `depth<=2` or `modified>=today`. |
| `parent:(…)`, `child:(…)`, `ancestor:(…)`, `descendant:(…)` | Nodes whose parent, any child, any ancestor or any descendant matches the subquery. |
| `sort:key`, `sort:-key` | Sort the results ascending or descending. The key is `name`, `type`, `created`, `modified`, `depth`, or a field name. Nodes with no value come last. |
| `group:key`, `group:-key` | Group the results (once per query, at the top level). `group:tagset`: one group per exact set of matching tags, most tags first (`#bank #errand` and `#errand #bank` are the same group). `group:tag`: one group per matching tag (a node with two matching tags is in both). `group:type`, `group:parent`, or `group:FIELD`: one group per value. `group:due/week` (or `/day`, `/month`, `/year`; also `created` and `modified`): date buckets, e.g. `2026-W48` (ISO weeks, UTC dates). `group:ancestor`: the top-level node each result is under (`group:ancestor/2` for depth 2). `-` reverses the group order; groups with no tag or value come last. Shown on the full-page results (web) and the TUI results list. |

- **Dates:** date and datetime comparisons accept `YYYY-MM-DD` or relative
  dates: `today`, `yesterday`, `tomorrow`, and `±N` followed by `d` (days),
  `w` (weeks), `m` (months), `y` (years) or `h` (hours). For example,
  `due<=+7d` means due within a week, and `created>=-1m` means created in the
  last month.
- **Checkboxes:** an unset checkbox counts as `false`, so `completed=false`
  finds open items.
- **Matching tags** (for `group:tag` / `group:tagset`): a node's tags that
  match the query's positive `#tag` terms (all its tags if there are none).

### Examples

```text
(#work OR #home) completed=false due<=+7d sort:due
(#bank OR #errand OR #shopping) completed=false group:tagset
completed=false due<=+4w group:due/week sort:due
type:Todo completed=false group:ancestor
type:Todo -completed=true under:"Shopping"
#project/* has:notes modified>=-2w
parent:(type:Project) is:leaf
amount>100 currency~AUD
```

## 7. Tags

A node's tags come from three sources. The details screen marks each tag with
its source(s): `(m)`, `(p)` and/or `(t)`.

| Source | Where it comes from |
|--------|---------------------|
| **parsed** `(p)` | `#hashtags` written in the node's name, notes, or string/text/url fields. They update automatically when the text changes. |
| **manual** `(m)` | Tags added with `#`, `ctrl+g`, or the details screen. |
| **type** `(t)` | The default tags of the node's type and its ancestor types. |

- **Tag syntax:** a tag is `#` followed by letters, digits, `_`, `@`, `-` or
  `/`, and it must contain at least one letter. The `#` must be at the start of
  the text, after a space, or after `( [ { " '`.
- Tags are stored in lowercase.
- A `/` makes tags nested: `#work/clientA` is a subtag of `#work`. Use `#work/*`
  in queries to match `#work` and all its subtags.
- To browse, rename or merge tags, use the [Tags browser](#142-tags-browser)
  (`:tags`).

## 8. Node types and fields

Every database has its own tree of **types**, separate from the node tree. The
built-in root type is `Node`; it cannot be renamed or deleted. Every node has
exactly one type.

- **Inheritance between types.** A type has its own fields plus every field of
  its ancestor types. Icon, colour, default tags and "New children are" are
  also inherited unless a subtype sets its own.
- **No inheritance between nodes.** A child node does not get fields from its
  parent node.
- A node's fields come from its type chain plus its own **ad-hoc** fields.

### 8.1 The type tree

Open it with `g t` or `:types`.

| Key | Action |
|-----|--------|
| `j` `k` `h` `l`, `z a` | navigate and fold, as in the node tree |
| `o` / `O` | add a sibling type below / above |
| `a` | add a child type (a subtype) |
| `i` | rename the type |
| `e` / `Enter` | open the [type editor](#82-the-type-editor) |
| `d d` | Delete the type. If nodes use it, you are offered the option to reassign them to the parent type. |
| `J` / `K` | move the type down / up among its siblings |
| `>` / `<` | indent / outdent in the type tree |
| `M` | move the type under another type (picker) |
| `s` | show every node of this type, including subtypes |
| `u` / `ctrl+r` | undo / redo |
| `q` / `Esc` / `g t` | back |

### 8.2 The type editor

Each row is a property of the type, followed by a list of its fields.

| Row | `Enter` / `i` / `e` does |
|-----|--------------------------|
| Name | rename the type |
| Inherits from | (shows the parent chain) |
| Icon | Set one glyph to show before node names. Leave it empty to inherit. |
| Colour | Set the colour of node names, e.g. `red` or `#ff8800`. Leave it empty to inherit. |
| Default tags | Set tags that every node of this type gets, e.g. `#task #work`. |
| Children are | Pick the type that **new child nodes** get. Choose `(none)` to inherit, or to use plain `Node`. |
| own field | open the [field definition editor](#84-field-definition-editor) |
| inherited field | Create or edit this type's **override** of the inherited field. An override can tighten options, such as making the field required. |

| Key | Action |
|-----|--------|
| `a` | Add a field to this type: enter the name, then pick the kind. For `enum`, also enter the allowed values. |
| `o` | override the inherited field under the cursor |
| `d d` | Delete an own field (asks to confirm and shows how many values will be lost), or remove an override. |
| `u` / `ctrl+r` | undo / redo |

### 8.3 Field kinds

| Kind | Values | Notes |
|------|--------|-------|
| `string` | single-line text | Hashtags in it are parsed. |
| `text` | multi-line text | Edited in `$EDITOR`. It can be viewed as Markdown (press `v` on the field in details). Hashtags are parsed. |
| `integer` | whole number | supports min/max |
| `float` | decimal number | supports min/max |
| `currency` | `amount [CODE]`, e.g. `12.50 USD` | Without a code, `default_currency` (AUD) is used. |
| `boolean` | yes / no | `Enter` toggles it in details. |
| `checkbox` | ☐ / ☑ (/ ☒ cancelled) | Shown beside the name in the tree, and toggled with `c`. An unset checkbox counts as `false`. **Allow cancelled** adds a third state. |
| `date` | `YYYY-MM-DD` | Relative dates work in queries. |
| `datetime` | `YYYY-MM-DD HH:MM` (local time) | |
| `enum` | one of a fixed list | Picked from a list. |
| `url` | a link | `g x` in details opens it in the browser (http, https, mailto and ftp only). |
| `node_link` | a reference to another node | Picked from a node list; `g d` in details follows it. |
| `spreadsheet` | a grid with formulas | See [Spreadsheets](#12-spreadsheets). |

### 8.4 Field definition editor

To open it, press `f` on a field in details, or `Enter` on an own field in the
type editor. Each row is one option. `Enter` / `i` / `e` edits the option;
`d d` / `x` clears it.

| Option | Meaning |
|--------|---------|
| Name | the field name |
| Kind | Changing the kind **converts all existing values** to the new kind. |
| Required | Toggle. A node with no value for a required field shows a red `!` in the tree and `required!` in details. |
| Default | the value used when nothing is set |
| Min / Max | limits for numbers and dates; for text kinds, length limits |
| Regex | a pattern that values must match |
| Enum values | the allowed values, separated by commas |
| Rollup | `none`, `sum`, `count`, `avg`, `min` or `max`, computed over a node's descendants and shown in details |
| Allow cancelled | checkboxes only: adds the ☒ cancelled state |

When you edit an override, Name and Kind are fixed by the base type, and
clearing an option resets it to the inherited value.

### 8.5 Ad-hoc fields

An ad-hoc field belongs to one node only, not to its type.

- **Add:** press `a` in details, or use `:field add NAME KIND [VALUE]` on a
  selection.
- **Delete:** press `D` in details, `d f` in the tree, or use
  `:field delete [NAME]`.
- **Promote** (`P` in details): turn an ad-hoc field into a field of the node's
  type or one of its ancestor types. The value is kept.
- **Move** (`M` in details): move a field and its value to another node.

## 9. Details screen

Press `e` on a node in the tree, or on a search result, to open its details.
Rows: Name, Type (the full chain), Path, Tags (with their sources), Created,
Modified, Notes (the first lines), Branch, then **Fields**, then **Rollups**
over descendants.

| Key | Action |
|-----|--------|
| `Enter` / `i` | **Edit the row under the cursor.** On Name, rename. On Type, change the type. On Tags, edit manual tags. On Notes, open `$EDITOR`. On Branch, open Branches. On a field, edit its value. |
| `a` | Add an ad-hoc field: name, kind, enum values if needed, then the value. |
| `d d` / `Delete` | clear the field's value |
| `D` | delete the ad-hoc field (asks to confirm) |
| `f` | open the field's definition |
| `P` | promote the ad-hoc field to a type |
| `M` | move the field to another node |
| `g d` | follow a `node_link` field to the linked node |
| `g x` | open a `url` field in the web browser |
| `T` | change the node's type |
| `#` | edit manual tags |
| `v` | View notes as Markdown. On a `text` field, view that field instead. |
| `E` | edit notes in `$EDITOR` |
| `ctrl+g` | [edit the whole node in `$EDITOR`](#10-editing-a-whole-node-in-editor-ctrlg) |
| `S` | Open a spreadsheet: the field under the cursor, the only one, or one you pick. |
| `B` | Branches |
| `s` | Snapshots |
| `u` / `ctrl+r` | undo / redo |
| `q` / `Esc` | back |

How editing a value works depends on the field kind:

- **checkbox:** cycles through its states.
- **boolean:** toggles.
- **enum:** opens a picker.
- **node_link:** opens a node picker.
- **text:** opens `$EDITOR`.
- **spreadsheet:** opens the grid.
- **anything else:** prompts on the bottom line with a format hint. Entering an
  empty value clears the field.

## 10. Editing a whole node in `$EDITOR` (`ctrl+g`)

`ctrl+g` (in the tree or in details) opens the node as a single text document:

```text
# Edit this node, save and quit to apply (one undo step).
# …
Name: Buy milk #shopping
Tags: #home #errand

@@@ notes
free text, any lines

@@@ field: where
at the shop
```

- **Header lines:** `Name:` and `Tags:` (manual tags). Lines starting with `#`
  in the header are comments.
- **Sections:** each `@@@` line starts a section. The body is taken verbatim.
  `string` and `url` fields must stay on one line, and an empty body clears the
  field.
- Only `string`, `text` and `url` fields appear in the document.
- **Saving:** save and quit to apply everything as **one undo step**. Quit
  without saving to cancel.
- **Mistakes:** if you make a mistake (an invalid tag, a multi-line string),
  the editor reopens with `# ERROR:` lines at the top and your edits kept.
- **Which editor:** the config's `editor` setting, then `$VISUAL`, then
  `$EDITOR`, then `vi`.

### Subtree notes as one document (`g n`, web: node page → subtree notes)

`g n` in the tree opens the names and notes of the current node **and
everything below it** as one document in `$EDITOR`. On the web, the
subtree-notes button next to a node's Notes heading (or `N` on a tree row)
opens `node/ID/notes`: a read-only summary of every node's notes rendered as
Markdown (tick *with notes only* to skip the empty ones), and **Edit all**,
which edits the same document in the browser.

```
@@@ [12] Garden
notes for Garden

@@@   [13] Beds #todo
Bed notes, can use
# markdown headings

@@@     [14] Tomatoes

@@@   Compost
a new node: no [id]
```

- One `@@@` line per node, in tree order: two spaces of indent per level
  below the root, the node id in brackets, then the name. The notes follow
  verbatim up to the next `@@@` line (the blank line before it is dropped).
- **Edit** any name or notes. **Add** a node with an `@@@` line without an
  `[id]`: it goes under the nearest line above it at one level less, after
  the sibling above it; new nodes can nest under each other.
- Removing, reordering or re-indenting existing sections is refused (use the
  tree for that), so nothing is deleted by accident.
- Saving is idempotent and writes only what you changed since opening
  (concurrent edits to other nodes survive), as **one undo step**. On a
  mistake the editor reopens with `# ERROR:` lines on top and your edits kept.
- A notes line that itself starts with `@@@` is shown with a leading `\`.

## 11. Markdown viewer and wiki links

Press `v` on a node to read its notes as rendered Markdown. In details, `v` on
a `text` field shows that field.

| Key | Action |
|-----|--------|
| `j` / `k`, `ctrl+d` / `ctrl+u`, `PageDown` / `PageUp`, `g g` / `G` | scroll |
| `t` | Toggle the table of contents on the left. It highlights the section you're reading; click an entry to jump there. |
| `T` | **Jump to a heading** with a picker (type to filter). |
| `f` / `g f` / `Enter` | **Follow a link.** A picker lists every link in the document: wiki links (with their status), heading anchors and URLs. |
| `b` | **Backlinks.** Lists the nodes whose notes or text fields link to this node; pick one to open it. |
| `g d` | go to this node in the tree |
| `ctrl+o` / `tab` | back / forward through the nodes you have viewed |
| `E` / `e` | edit the document in `$EDITOR` |
| `u` / `ctrl+r` | undo / redo |
| `?` / `F1` | help |
| `q` / `Esc` | back |

You can also click links in the rendered text. Web links (http, https, mailto,
ftp) open in your browser.

### Wiki link syntax

Notes and text fields can link to other nodes:

| Link | Target |
|------|--------|
| `[[Target]]` | Looked up relative to the current node first (its children). If not found and the target has no `/`, any node in the tree with that name. |
| `[[A/B]]` | the relative path A → B |
| `[[/A/B]]` | an absolute path from the top of the tree |
| `[[./Child]]`, `[[../Sibling]]`, `[[..]]` | strictly relative paths |
| `[[#42]]` | the node with ID 42 |
| `[[Target#Heading]]`, `[[#42#Heading]]` | a heading inside the target's notes |
| `[[#Heading]]` | a heading in the current note |
| `[[Target\|label]]` | shows `label` as the link text |

- **Name matching:** names are matched case-insensitively. A name also matches
  when its inline `#tags` are ignored.
- **Ambiguous links:** if several nodes match, a picker lets you choose.
- **Broken links:** treenode offers to **create** the missing node.
- **Checking:** `:check` reports broken wiki links.

## 12. Spreadsheets

Any node can hold one or more `spreadsheet` fields. Open one with `S` or
`:sheet` in the tree, or with `S` / `Enter` on the field in details.

- **Size:** up to 10,000 rows and 702 columns (A–ZZ).
- **Formula bar:** the top line shows the cell address (or range), then the raw
  content and, for formulas, `→ result`.
- **Range stats:** while a range is selected, the status line shows the cell
  count, sum and average.

### Normal mode

| Key | Action |
|-----|--------|
| `h` `j` `k` `l` / arrows | move one cell |
| `tab` / `shift+tab` | next / previous column |
| `^` / `Home`, `$` / `End` | first column / last used column |
| `g g`, `G` | first / last row |
| `ctrl+d` / `ctrl+u`, `PageDown` / `ctrl+f`, `PageUp` / `ctrl+b` | scroll by half a page / a page |
| `Enter` / `i` / `F2` | edit the cell, keeping its content |
| `=` | start a formula |
| `c` | replace the cell's content (start empty) |
| digits, `.`, `-`, `'` | start typing a value straight away (direct entry) |
| `x` / `Delete` / `Backspace` / `d d` | clear the cell or the selected range (just `d` in visual mode) |
| `v` | **visual mode**: select a range from the anchor to the cursor |
| `y` | Yank the cell or range. The displayed values are also copied to the system clipboard as tab-separated text. |
| `p` | Paste what you yanked at the cursor. Relative references adjust to the new position. When a range is selected, the copied block is repeated to fill it. |
| `g p` | Paste the system clipboard (tab-separated or plain lines) at the cursor. A terminal paste (bracketed paste) also works, including over SSH. |
| `o` / `O` | insert a row below / above |
| `a` / `A` | insert a column right / left |
| `d r` / `d c` | delete the current row / column |
| `>` `+` / `<` `_` | widen / narrow the column by 2 (between 4 and 60 characters) |
| `g a` | fit the column width to its contents |
| `I` | import a CSV file into the sheet (replaces its contents) |
| `W` | export the sheet to CSV, with computed values |
| `u` / `ctrl+r` | undo / redo |
| `?` / `F1` | help |
| `q` / `Esc` | Back. If a range is selected, the first press only clears it. |

Every edit, paste, insert, delete and resize is saved immediately as one undo
step.

### Edit mode (the formula bar)

| Key | Action |
|-----|--------|
| `Enter` | commit and move down |
| `tab` / `shift+tab` | commit and move right / left |
| `↑` / `↓` | Commit and move up / down. In a formula, at a position that expects a reference, these start Point mode instead. |
| `←` / `→` | In direct entry, commit and move. Otherwise they move the text cursor. Press `F2` to switch direct entry off. |
| `ctrl+p` | in a formula, start Point mode at the current cell |
| `F4` | Cycle the reference under the text cursor through `A1` → `$A$1` → `A$1` → `$A1`. |
| `Esc` | cancel the edit |

Unclosed parentheses are closed for you when you commit.

### Point mode (picking references with the keyboard)

While you type a formula, Point mode lets you pick cells instead of typing their
addresses:

- Move with `h` `j` `k` `l` or the arrows. `shift+arrows` extend a range; `v`
  toggles range mode.
- `ctrl+arrows` jump to the edge of the data (add `shift` to extend).
- Also: `g g`, `G`, `^`, `$`, `ctrl+d` / `ctrl+u`, `PageUp` / `PageDown`.
- `F4` cycles the `$` (absolute) style of the reference.
- Typing an operator or any other character (`+ - * / ^ & = < > : % ) ,` …)
  inserts it and returns to typing.
- `ctrl+p` returns to typing and keeps the reference. `Esc` cancels the
  reference.
- `Enter` / `tab` commits the whole formula.
- While editing a formula, **clicking** a cell inserts its reference;
  shift-click picks a range.

### Formulas

- **Operators:** `+ - * / ^`, `%` (percent), `&` (join text), and comparisons
  `= == <> != < <= > >=`.
- **Values:** numbers (`1,234.5`, `12%`), `"text"`, `TRUE` / `FALSE`, cell
  references `A1` / `$A$1`, and ranges `A1:B5`.
- **Functions:** `SUM MIN MAX MEDIAN PRODUCT STDEV COUNT COUNTA COUNTBLANK
  COUNTIF SUMIF IF IFERROR ISERROR ISBLANK ISNUMBER AND OR NOT ABS SIGN SQRT
  ROUND MOD LEN LOWER UPPER TRIM LEFT RIGHT MID`.
- **Errors:** `#DIV/0!`, `#CYCLE!` (circular reference), `#REF!`, `#NAME!`
  (unknown function), `#VALUE!`, `#NUM!`, `#ERROR!`.
- **Literal text:** start a cell with `'` to store it as text, so it is never
  read as a number or formula.

## 13. Branches and snapshots

### 13.1 Node branches

Open with `g b` / `:branches`, `B` in details, or `:branch NAME` (which creates
a branch and switches to it).

A branch is an alternative version of a node's **subtree**. Only the active
branch is shown in the tree. While a branch other than `main` is active, the
node is marked `[⎇ name]`.

| Key | Action |
|-----|--------|
| `Enter` | switch to the branch |
| `a` / `o` | create a new branch (a copy of the current state) and switch to it |
| `d` | Diff. By default this compares `main` with the branch under the cursor; with more branches, pick what to compare it with. |
| `P` | **Promote** the branch to `main`. The old main is saved as a snapshot first. |
| `F` | **Fork**: copy the branch out as a new sibling node |
| `r` | rename the branch |
| `x` / `Delete` | delete the branch (switch away from it first) |
| `s` | open this node's snapshots |
| `u` / `ctrl+r` | undo / redo |

Nodes in inactive branches are hidden from the tree. Search results and
bookmarks show them as `(in branch 'name')`.

### 13.2 Node snapshots

Open with `g s` / `:snapshots`, or `s` in details. `:snapshot [LABEL]` takes one
straight from the tree.

| Key | Action |
|-----|--------|
| `a` / `o` | take a snapshot (a blank label uses a timestamp) |
| `Enter` / `d` | diff the snapshot against the current state |
| `R` | restore in place (asks to confirm; can be undone) |
| `b` | restore into a new **branch** |
| `c` | restore as a **copy**, placed as a sibling node |
| `x` / `Delete` | delete the snapshot |
| `B` | open Branches |

### 13.3 Database snapshots

Open with `g S` / `:dbsnapshots`. `:dbsnapshot [LABEL]` takes one straight from
the tree. Each snapshot is a copy of the whole database, stored inside the same
file.

| Key | Action |
|-----|--------|
| `a` / `o` | take a database snapshot |
| `Enter` / `d` | Diff against the current state. Shows types added and removed, then node changes. |
| `R` | Restore the **entire** database. A safety snapshot of the current state is taken first. |
| `x` / `Delete` | delete the snapshot |

### 13.4 Diff view

Shows the differences as coloured lines (added, removed, changed). Scroll with
`j` / `k` and `g g` / `G`; `q` goes back.

## 14. List screens

### 14.1 Trash

`:trash`. Each row shows the deleted batch number, the name, how many nodes are
below it, where it was deleted from, and when.

| Key | Action |
|-----|--------|
| `r` / `Enter` | Restore to the original place, or to the top level if the original parent is gone. |
| `R` | restore the whole delete batch |
| `x` / `d d` | purge permanently (asks to confirm) |
| `X` | empty the trash (asks to confirm; can be undone with `u`) |
| `u` / `ctrl+r` | undo / redo |

### 14.2 Tags browser

`:tags` or `:tags QUERY`. Lists every tag with its node count, with nested
tags indented under their parents.

| Key | Action |
|-----|--------|
| `Enter` | show the nodes with this tag |
| `s` | add the nodes with this tag to the selection |
| `/` | filter the list by tag name, as you type |
| `f` | Set or edit a **node query filter**, so that only tags on matching nodes are counted. Blank clears it. |
| `F` | pick a saved search to use as the filter |
| `S` | save the current filter query as a saved search |
| `c` | clear the query filter |
| `r` | **Rename** the tag on every node. If the new name already exists, you are offered a **merge**. |
| `u` / `ctrl+r` | undo / redo |

While a query filter is active, `Enter` and `s` combine the tag with the
query.

### 14.3 Bookmarks

`:bookmarks`. Each row shows the mark letter (if any), the name, and the
node's path (or `(in trash)` / `(in branch …)`).

| Key | Action |
|-----|--------|
| `Enter` | jump to the node in the tree |
| `r` | rename the bookmark |
| `d d` / `x` | delete the bookmark |
| `J` / `K` | reorder |
| `u` / `ctrl+r` | undo / redo |

### 14.4 Saved searches

`:searches`.

| Key | Action |
|-----|--------|
| `Enter` | run the search and show the results |
| `p` | pin or unpin this search for `g F` and the web shortcuts |
| `v` | switch the shortcut between a results list and a tree filter |
| `f` | apply the search as the **tree filter** and return to the tree |
| `s` | add the matches to the selection |
| `t` | open the Tags browser limited to the search |
| `a` / `o` | add a search: name, then query (the query is checked first) |
| `e` / `i` | edit the query |
| `r` | rename the search |
| `d d` / `x` | delete the search |
| `J` / `K` | reorder |
| `u` / `ctrl+r` | undo / redo |

### 14.5 Search results

Opened by `:search`, saved searches, the Tags browser, `s` in the type tree, and
the integrity check. Matches are marked `●` if they are in the selection, and
each row shows the parent path.

| Key | Action |
|-----|--------|
| `Enter` | jump to the node in the tree |
| `space` | toggle the node in the selection |
| `a` | select all the matches |
| `e` | open details |
| `f` | **refine** the query and re-run it in place |
| `F` | apply the query as the tree filter and return to the tree |
| `T` | open the Tags browser limited to the query |
| `S` | save the query as a saved search |

### 14.6 Undo history

`:undolist`. Lists every action with its time, newest first. Actions that have
been undone are dimmed.

| Key | Action |
|-----|--------|
| `Enter` | undo or redo until the state is just after this action |
| `u` / `ctrl+r` | undo / redo one step |
| `C` | clear the history (asks to confirm) |

### 14.7 Integrity check

`:check`. If everything is fine, the status line shows `no problems found`.
Otherwise this screen lists each issue as `✓ fixable` or `! manual`:

- trashed nodes still attached to the tree
- field definitions whose owner is missing
- field values left behind on nodes that no longer have the field
- link fields pointing at missing nodes
- broken wiki links
- nodes missing required values
- out-of-date hashtag caches
- inconsistent branch state

| Key | Action |
|-----|--------|
| `Enter` | show the affected nodes |
| `R` | Repair every fixable issue, as one undo step. `:check --repair` does the same from the tree. |
| `u` / `ctrl+r` | undo / redo |

### 14.8 Help

`F1` on any screen. It lists the screen's current keys, including your
rebindings. On the tree screen it also lists every `:` command and the query
syntax.

| Key | Action |
|-----|--------|
| `/` | search the help, as you type |
| `n` / `N` | next / previous match |
| `w` | write the help to a text file |

### 14.9 Batch Planner

Try a grocery run. Paste `[ ] Buy milk #shop` as an outline, then press `g r`
to open the Planner. Press `c` for setup and `a` to add a context. Enter
`Grocer`, `shop`, then accept cost `1`. Press `q` to return to the plan.
Move to the task and press Space to check it off in the tree. Press `u`
to undo the change.

The Planner uses the same profiles, contexts, settings and session data as
the web app. Press `P` to choose a profile. In the profile list, use `a` to
add, `r` to rename and `d d` to delete. Each profile has its own session.
The TUI remembers your choice while it is running.

In setup (`c`), select **Display mode** and press Enter to switch modes for
the current profile. **All matching groups** is the default. A task appears
in every eligible context and checking it off once completes it everywhere.
**Optimised stops** assigns each task to one stop and lists unused matches
under **Alternatives**. **Match tags** controls which contexts qualify in
either mode.

| Key in the plan | Action |
|---|---|
| `Enter` | Jump to a task in the tree or fold and unfold a group. |
| `e`, `v`, `E` | Open details, read notes or edit notes in your editor. A ¶ marks tasks with notes. |
| Space, `b` | Complete or reopen a task with a checkbox. For an ordered chain, advance the active step or go back one step. |
| `J`, `K` | Move the current stop down or up. Ordered steps still take precedence. |
| `V` | Mark a stop visited. Use on a row under Visited to undo a visit. A second visit can exhaust a stop for remaining tasks. |
| `p`, `x` | Pause or resume a task, or hide it until edited. Use `x` on a hidden task to restore it. |
| `a` | Assign a flexible task to a place. Clear the input to remove its assignment. |
| `+`, `*` | Pin a place by name, or toggle the pin on a stop or alternative. |
| `N` | Reset visits, stop order, pinned places and step progress. Keep paused and hidden items and place assignments. |
| `u`, `ctrl+r` | Undo and redo. |

In setup, use `Enter` to edit a context or change a setting, `p` to pin a
context, `J` and `K` to reorder contexts, and `d d` to delete one. Settings
include the scope query, tag prefix, Any/All matching, inheritance and
grouping. Separate tags with spaces. Enter aliases as `grocer=shop, hw=hardware`
and parent rules as `shop=food errands, hardware=errands`. Clear a setting
to remove its rules. To resume a task muted by a tag, remove that tag from
Muted tags. See the [errands guide](PLANNER_ERRANDS_GUIDE.md) for examples.

### 14.10 Favourite lists and pinned searches

Press `*` in Details or run `:favourite` on the tree. From anywhere in the
tree, `g f` opens a picker of live favourites. Choosing one clears the filter
and selection and shows its children. Press `o` to add an item, including in
an empty list. Press `g u` to go up one level.

In `:searches`, press `p` to pin a search and `v` to set its shortcut view.
From the tree, `g F` opens the pinned search picker. List opens results.
Tree applies a filter within the current hoist. Choose the same filter again
to clear it. Pins, view choices and stars sync across devices.

### 14.11 Replica history and read-only servers

Open `:log` or press `g l`. A replica starts with its own history, available
offline. Press `R` to fetch server history, including changes made on other
devices. Press `R` again to return to the local log. Server events stay on
the server. Use `/` to filter, `s` to cycle sources, `a` to toggle node scope,
`m` for older events and `r` to refresh or retry. Enter jumps to a live node
in your local tree. Sync first if that node hasn't reached this device yet.

When the status bar shows **remote read-only**, you can browse and sync
changes from the server. Edits, undo and redo are blocked. If the server
refused a push, the replica keeps those edits and defers incoming changes
until it can send them safely. Automatic sync checks for restored write
access, or use `:sync` to retry manually. Opening the local file with
`--readonly` also disables sync because pulls need to update the file.

Desktops using schema 16 or earlier need an upgrade before syncing a
database with Planner data.

### 14.12 Voice readouts

Open `:voices` and press Enter to see what the web app would speak. Each
item uses the configured word limit and tag handling. Enter on a phrase
jumps to its node. From the readout list, `f` shows the full matching nodes,
`w` changes the word limit (zero means all words), `t` toggles skipping tags
and `p` toggles a favourite. Audio playback remains in the browser.

## 15. Pickers

Pickers are full-screen lists with a filter box at the top. They are used for
`ctrl+p`, `M`, `T`, choosing types, choosing enum values, links and so on.

| Key | Action |
|-----|--------|
| type | filter the list (name contains; the status line shows `shown of total`) |
| `↓` / `ctrl+n` / `ctrl+j`, `↑` / `ctrl+p` / `ctrl+k` | move through the list |
| `PageDown` / `PageUp` | move by a page |
| `ctrl+f` | switch between fuzzy-path and name-contains matching, where available |
| `Enter` / click | choose |
| `Esc` | cancel |

A picker shows at most 500 rows; keep typing to narrow the list.

## 16. Import, export and clipboard

```text
:import [FMT] PATH [--top]      # under the cursor node, or at top level with --top
:export [FMT] PATH [--subtree]  # whole tree / hoisted subtree, or the selection/cursor subtrees
```

`FMT` can be omitted when the file extension makes it clear.

| FMT | Extensions | Contents |
|-----|------------|----------|
| `json` | `.json` | **Full fidelity**: types, fields, values, tags, notes. Subtree exports include only the types & bookmarks used by that subtree. Import also accepts bare node objects/arrays and shorthand `"fields": {"k": v}` maps. |
| `jsonl` | `.jsonl`, `.ndjson` | **JSON Lines**: one node object per line (with optional recursive `children`, shorthand `fields`, `tags`, `notes`). Supports `--merge` / `--merge-key`. |
| `opml` | `.opml`, `.xml` | an outline, readable by other outliners |
| `md` | `.md`, `.markdown` | Nested bullets, with notes as indented paragraphs. Import also understands `#` headings and numbered lists. |
| `csv` | `.csv` | One row per node: `id, parent_id, path, name, type, tags, notes`, then one column per field. Import rebuilds the hierarchy from `id` / `parent_id`, or from `path` when those are missing. |
| `txt` | `.txt` | Indented plain text: one name per line, 2 spaces per level. |

- An import is a single undo step.
- **CLI import / export:** run `treenode export DB.db [OUT|-] [--fmt FMT] [--subtree TARGET ...]` and `treenode import DB.db [IN|-] [--fmt FMT] [--target TARGET] [--child|--below|--above|--top] [--merge] [--merge-key FIELD]` from the shell (`TARGET` is `#ID` or a slash path like `"Belongings/Kitchen"`).
- **Clipboard:** `Y` copies the subtrees as indented text. `:yank path|name`
  copies the path or name. `g p` pastes indented text as new nodes.
- **How copying works:** treenode writes to the clipboard with the terminal's
  OSC 52 escape code, which works over SSH, and also with `wl-copy`, `xclip`,
  `xsel` or `pbcopy`.
- **Pasting** (`g p`) needs one of `wl-paste`, `xclip`, `xsel` or `pbpaste`.
  In spreadsheets you can also paste through the terminal itself (bracketed
  paste).

## 17. Integrity check, backups and safety

- **Trash first.** `d d` moves nodes to the trash, never deleting them
  outright. Use `:trash` to restore or purge them.
- **Undo is persistent**, as described in [section 4.9](#49-undo-and-redo).
- **Backups:** the database is backed up automatically on start (see
  [section 1](#1-starting-treenode)). `:backup` makes one now and shows where
  it was written.
- **Snapshots** of a node or the whole database let you roll back further; see
  [section 13](#13-branches-and-snapshots).
- **Integrity check:** `:check` / `:check --repair`; see
  [section 14.7](#147-integrity-check).
- **Read-only:** `--readonly` protects a file you only want to look at.

## 18. Working with others at the same time

Several terminals and browser sessions (via the web app) can have the same
`.db` file open at once.

- Each checks for other sessions' edits about once a second and redraws. The
  tree shows `updated with changes from another session`.
- Edits are merged field by field: when two sessions change the same field, the
  most recent change wins.
- Undo only undoes your own actions. It is refused, with a message, if someone
  else has changed the same thing since.

## 19. Configuration

The config file is `~/.config/treenode/config.json` (or
`$XDG_CONFIG_HOME/treenode/config.json`). It is created with the defaults the
first time treenode runs. Unknown or invalid keys are reported in a warning
when treenode starts, and the default is used instead.

```json
{
  "editor": null,
  "undo_depth": 1000,
  "backup": { "enabled": true, "keep": 5 },
  "default_currency": "AUD",
  "date_format": "%Y-%m-%d",
  "datetime_format": "%Y-%m-%d %H:%M",
  "tree": { "show_tags": true, "row_fields": [], "indent": 2 },
  "keybindings": {}
}
```

| Key | Meaning |
|-----|---------|
| `editor` | The command used for `E`, `ctrl+g` and text fields. `null` means use `$VISUAL`, then `$EDITOR`, then `vi`. Arguments are allowed, e.g. `"code --wait"`. |
| `undo_depth` | how many undo steps to keep |
| `backup.enabled`, `backup.keep` | whether to back up on start, and how many backups to keep |
| `default_currency` | the code used when a currency value has none |
| `date_format`, `datetime_format` | `strftime` formats used to display dates |
| `tree.show_tags` | show tags on tree rows |
| `tree.row_fields` | field names to show on tree rows, e.g. `["due", "status"]` |
| `tree.indent` | spaces per tree level |
| `keybindings` | key overrides; see below |

### Web app toasts (`~/.config/treenode/web-toasts.json`)

Every toast in the web app (the short message after an action, e.g. "renamed")
has an id. `treenode-web` keeps a list of them in
`~/.config/treenode/web-toasts.json`, one per line with an example message,
in sections: messages after an action, then error toasts (something failed),
then "can't do that yet" toasts (e.g. nothing selected). The section headings
are `//` comment lines; plain JSON has no comments, but treenode-web skips
them when it reads the file:

```jsonc
{
  // ---- Messages after an action ----
  "node.notes_saved": {"on": true, "example": "notes saved"},
  "node.renamed": {"on": false, "example": "renamed"},
  ...
  // ---- Errors: something failed or is broken (shown in red) ----
  "op.failed": {"on": true, "example": "an edit failed: its error message"},
  ...
  // ---- Errors: can't do that yet, e.g. nothing selected, no query (shown in red) ----
  "selection.empty": {"on": true, "example": "nothing selected"},
  ...
}
```

Set `"on": false` for the toasts you don't want (error toasts too), then
restart the server (`sudo systemctl restart treenode-web`) and reload the
page. The server creates the file on first start and updates it at each
start: new toasts are added as on, your choices are kept (comments you add
yourself are not). An entry for a toast
that no longer exists is kept and reported in the server log.
`treenode-web --list-toasts` prints the list with the ones switched off marked.

### Rebinding keys

Override bindings by action name. A key of the form `screen.action` affects one
screen; a plain `action` affects every screen that has that action. The value
**replaces** the default keys, so include them if you want to keep them.

```json
{
  "keybindings": {
    "tree.delete": ["d d", "delete"],
    "tree.quit": ["Z Z", "ctrl+q"],
    "back": ["q", "escape", "backspace"]
  }
}
```

- **Key syntax:** sequences are space-separated tokens. A printable key is
  written as the character itself (`J`, `>`, `#`). Other keys use their names:
  `space`, `enter`, `escape`, `tab`, `up`, `pagedown`, `f1`, `ctrl+x`,
  `shift+tab`. `<letter>` stands for any letter.
- **Screen names:** `tree`, `details`, `types`, `type_editor`, `field`,
  `markdown`, `spreadsheet`, `help`, `trash`, `tags`, `bookmarks`, `searches`,
  `results`, `undo`, `check`, `branches`, `node_snapshots`, `db_snapshots`,
  `diff`.
- **Action names:** `F1` on a screen lists its keys; the action names are the
  `do_…` names in `src/treenode/ui/keymap.py` and each screen's `KEYMAP`.

## 20. Recipe: a todo list

1. `g t` to open the type tree. With the cursor on `Node`, press `a` and type
   `Todo`.
2. `e` to edit `Todo`, then `a` to add a field: `completed`, kind `checkbox`.
   Then `q`.
3. `o` to add `Todo list`, `e`, then press `Enter` on **Children are** and pick
   `Todo`. Then `q`, `q`.
4. In the tree, create the list node, then press `T` and pick `Todo list`.
5. With the cursor on the list, press `a` to add items. They become `Todo`
   items with ☐ boxes. `g p` pastes several at once from the clipboard.
6. Press `c` on an item to check it off.
7. To see what is still open, run
   `:filter under:"My list" completed=false`, or save it with
   `:search save open under:"My list" completed=false`.

Notes:

- Moving existing nodes under a list does not change their type. Select them
  and press `T`.
- For nested sub-tasks, set `Todo`'s **Children are** to `Todo`.
