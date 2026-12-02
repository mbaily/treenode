# treenode — Specification (v1)

A full-screen, keyboard-driven terminal editor for arbitrary hierarchical trees of nodes, built with Python + Textual, storing everything in a single self-contained SQLite file.

---

## 1. Platform & project

| Item | Decision |
|---|---|
| Language | Python 3.14 |
| UI framework | Textual |
| Package / env manager | uv |
| Tests | pytest (core logic unit tests + Textual `Pilot` UI tests) |
| Storage | SQLite only, for all tree data. One file = one fully independent tree database. |
| Preferences | One global user-editable JSON file (see §13). This is the only non-SQLite file the app reads. |

### 1.1 Command line

```
treenode PATH.db [--readonly]
```

- `PATH.db` is created (with schema) if it does not exist.
- `--readonly`: open with SQLite `mode=ro`; every mutating action is disabled (and shown as such), undo/redo unavailable, no startup backup.
- Schema version is stored in the file; the app migrates older files forward on open (never in readonly mode — it refuses with a message instead).

---

## 2. Core concepts

- **Node** — an item in the main tree. Has: name, type, notes, hashtags, fields, created/modified timestamps.
- **Strict tree** — every node has exactly one parent (or none = top level). Multiple top-level nodes are allowed. No multi-parent / graph structure; cross-references are done with *node-link fields*.
- **Ordered siblings** — siblings have a user-controlled manual order.
- **Names** — free text, need not be unique among siblings. Empty names are not allowed.
- **Type** — every node has exactly one type. Types live in a separate **type tree** in the same database; a type's position in that tree defines its inheritance (§5).
- **Fields** — typed values on a node; either inherited from the node's type or ad-hoc on the node itself (§6).
- **Hashtags** — lowercase tags derived from text plus manually-added tags (§4).

---

## 3. Data model (SQLite)

Indicative schema; implementation may adjust names but must keep semantics. All timestamps are stored as UTC ISO-8601 strings and displayed in local time.

```sql
meta(key TEXT PRIMARY KEY, value TEXT)          -- schema_version, file_uuid, undo cursor, etc.

node(
  id INTEGER PRIMARY KEY,
  parent_id INTEGER NULL REFERENCES node(id),   -- NULL = top level
  position INTEGER NOT NULL,                    -- sibling order
  type_id INTEGER NOT NULL REFERENCES type(id),
  name TEXT NOT NULL,
  notes TEXT NOT NULL DEFAULT '',
  expanded INTEGER NOT NULL DEFAULT 0,          -- persisted fold state
  created_at TEXT NOT NULL,
  modified_at TEXT NOT NULL,
  deleted_at TEXT NULL,                         -- non-NULL = root of a trashed subtree
  deleted_batch INTEGER NULL,                   -- groups nodes trashed in one action
  orig_parent_id INTEGER NULL, orig_position INTEGER NULL  -- for restore
)

node_tag(node_id, tag TEXT, source TEXT CHECK(source IN ('parsed','manual')),
         PRIMARY KEY(node_id, tag, source))

type(
  id INTEGER PRIMARY KEY,
  parent_id INTEGER NULL REFERENCES type(id),   -- NULL only for built-in root type "Node"
  position INTEGER NOT NULL,
  name TEXT NOT NULL UNIQUE,
  icon TEXT NULL, color TEXT NULL,              -- NULL = inherit
  builtin INTEGER NOT NULL DEFAULT 0
)
type_default_tag(type_id, tag)

field_def(
  id INTEGER PRIMARY KEY,
  owner_kind TEXT CHECK(owner_kind IN ('type','node')),  -- type field or ad-hoc node field
  owner_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,             -- see §6.1
  position INTEGER NOT NULL,
  required INTEGER NOT NULL DEFAULT 0,
  default_value TEXT NULL,
  min_value TEXT NULL, max_value TEXT NULL,
  regex TEXT NULL,
  enum_values TEXT NULL,          -- JSON array
  rollup TEXT NULL,               -- none|sum|count|avg|min|max
  overrides_def_id INTEGER NULL   -- subtype override of an inherited def (default/validation only)
)

field_value(
  node_id INTEGER, field_def_id INTEGER,
  value_text TEXT,                -- canonical string form
  value_num REAL NULL,            -- numeric/date projection for sorting & queries
  currency_code TEXT NULL,        -- currency fields only
  PRIMARY KEY(node_id, field_def_id)
)

bookmark(id, letter TEXT NULL UNIQUE, name TEXT, node_id, position)
saved_search(id, name TEXT UNIQUE, query TEXT, position)

undo_entry(id INTEGER PRIMARY KEY, group_id INTEGER, seq INTEGER,
           label TEXT, forward TEXT, inverse TEXT, created_at TEXT)  -- JSON op payloads
```

Indexes on `node(parent_id, position)`, `node(name)`, `node_tag(tag)`, `field_value(field_def_id, value_num)`.

### 3.1 Scale

Target: up to ~100k nodes per file with responsive UI.
- Tree children are loaded lazily on expand.
- An in-memory index `id → (parent_id, position, name, type_id)` is built at open (target < 1 s for 100k) and kept in sync; it powers path rendering, incremental search and pickers.

---

## 4. Hashtags

### 4.1 Syntax

A hashtag is matched when **all** hold:

1. `#` is at the start of the text or preceded by whitespace or one of `( [ { " '`.
2. It is followed by a body of characters from: Unicode letters, digits, `_`, `@`, `-`, `/`.
3. Trailing `-` and `/` are stripped from the body (`#tag-` → `#tag`). Other trailing punctuation (`.`, `,`, `!`, `?`, `:`, `;`, `)` …) is never part of the body anyway.
4. The body contains **at least one letter**.

All tags are normalised to **lowercase**; matching is case-insensitive.

| Text | Result |
|---|---|
| `#1` | not a tag |
| `#3ewgw` | `#3ewgw` |
| `#@weggw` | `#@weggw` |
| `##` | not a tag |
| `#@` | not a tag |
| `#a-b` | `#a-b` |
| `#work/clientA` | `#work/clienta` (nested tag) |
| `foo#bar` | not a tag |
| `end of #sentence.` | `#sentence` |
| `(#x)` | `#x` |

### 4.2 Sources

A node's effective tag set is the union of:

- **parsed** — extracted from name, notes, and all `string` / `text` / `url` field values. Recomputed on every save of those; never edited directly.
- **manual** — added/removed by the user directly.
- **type** — default tags of the node's type and its ancestors (computed, not stored per node).

The hashtags display marks the source of each tag. Removing a parsed tag from the hashtag editor is not allowed (user is told to edit the source text).

### 4.3 Nested tags

`#a/b` is a single tag. Queries and the tag browser treat `#a` as matching `#a` and `#a/…` when using `#a/*`.

---

## 5. Types

- Types form their own tree, edited with the same tree screen/keys as nodes (toggle with `gt` or `:types`).
- Built-in root type **`Node`**: no fields, cannot be deleted or renamed. All other types descend from it. New nodes are of type `Node` unless created with `:new TypeName`.
- **Inheritance (v1)**: a type has its own field defs plus all field defs of its ancestors.
  - A subtype may *override* an inherited field's default and validation (required/min/max/regex/enum values), but not its kind or name.
  - A type may not define a field whose name collides with an inherited field.
  - `icon` and `color` inherit when unset. Default tags are the union along the chain.
  - Moving a type in the type tree is blocked if it would create a field-name collision in it or its descendants.
- **Type attributes v1**: name, icon (single glyph), colour, default tags, field defs, and **New children are** (`child_type_id`, schema v3): the type a new node created under a node of this type gets when no type is chosen (inherited by subtypes; an explicitly chosen type wins; applies to TUI/web creation and text/CSV pastes). *Templates and allowed-child-types are out of scope for v1.*
- **Changing a node's type**: fields not defined by the new type are converted to ad-hoc fields on the node (no data lost). Ad-hoc fields whose name matches a field of the new type are absorbed into it if the value converts to the new kind; otherwise the ad-hoc field is renamed `name (old)`.
- **Deleting a type**:
  - Its child types are reparented to its parent type.
  - If nodes use it, the user is prompted: *cancel* or *reassign those nodes to the parent type* (with the field conversion above).
- **Promote ad-hoc field**: action on an ad-hoc field: "promote to type field" adds the def to the node's type (or a chosen ancestor) and migrates values on all nodes of that type that have a same-named, convertible ad-hoc field.

---

## 6. Fields

### 6.1 Kinds

| Kind | Storage | Notes |
|---|---|---|
| `string` | text | single line; tag-parsed |
| `text` | text | multiline; edit inline or in `$EDITOR`; tag-parsed |
| `integer` | text + num | arbitrary-precision int |
| `float` | text + num | |
| `currency` | decimal text + num + `currency_code` | `Decimal`, ISO-4217 code **per value**; default code from config |
| `boolean` | `true`/`false` | |
| `date` | `YYYY-MM-DD` | num = ordinal |
| `datetime` | UTC ISO-8601 | shown in local time |
| `enum` | text | one of `enum_values` |
| `url` | text | tag-parsed; `gx` opens in browser |
| `node_link` | target node id | shows target path; `gd` jumps to target; trashed target shown as "(in trash)"; purged target → value cleared |

### 6.2 Field options (both type fields and ad-hoc fields)

`required`, `default`, `min`/`max` (numeric value, date, or string length), `regex` (string/text/url), `enum_values`, `rollup`.

- New nodes get defaults for all type fields.
- Edits violating validation are rejected with an inline message.
- A required field cannot be cleared. Nodes missing required values (e.g. after a type change) get a `!` marker in the tree and are reported by `:check`.

### 6.3 Ad-hoc fields

Any node can have additional fields with any kind and options. Names must be unique across the node's effective field set (type + ad-hoc).

### 6.4 Rollups

A field def with `rollup` ≠ `none` shows an aggregate over the node's subtree (all descendants having a field of that name): `sum`, `count`, `avg`, `min`, `max`. Currency rollups aggregate per currency code (e.g. `120.00 AUD + 15.50 USD`). Rollups show on the details screen and optionally in tree rows (§13 `tree.row_fields`). Computed on demand, cached per screen render.

---

## 7. Screens & layout

**Every screen is full-screen. There are no side panels.** Opening anything from the tree replaces the screen; screens form a stack; `Esc`/`q` pops back. A one-line **status bar** sits at the bottom of every screen (mode, file name, selection count, readonly flag, messages). Confirmations and short prompts happen in the status line, vim-style (`Delete 12 nodes? [y/N]`), not in popups.

| Screen | Purpose |
|---|---|
| **Tree** (main) | The node tree. Rows: fold marker, type icon (coloured), name, tags, optional row fields, `!` marker. Selected rows highlighted. Breadcrumb at top when hoisted. |
| **Type tree** | Same widget for types. |
| **Details** | Name, type, path, tags (with source), all fields (type then ad-hoc), rollups, notes (plain text), created/modified. Fields edited inline. |
| **Field def editor** | Create/edit a field def (on a type or ad-hoc on a node). |
| **Node picker** | Pick a node (link field target, move target, jump). See §9. |
| **Fuzzy finder** | Separate fuzzy-path node finder (§9.2). |
| **Command palette** | `:` — incremental-search list of all commands; accepts typed commands with args. |
| **Search results** | Flat list (with paths) of nodes matching a saved search / query; can select all into tree selection. |
| **Trash** | Trashed subtrees by deletion batch; restore / purge / empty. |
| **Tag browser** | All tags with counts; filter, jump, rename/merge. |
| **Bookmarks** | List, rename, reorder, delete, jump. |
| **Saved searches** | List, edit, run, delete. |
| **Undo history** | List of undo groups with labels; jump to a point; clear. |
| **Help** | Current keymap (reflects config). |

---

## 8. Selection

Selection is a set of node ids, independent from the cursor, persisting across screen changes until cleared.

- `Space` toggle cursor node · `V` visual-line mode (range select by moving, `Esc`/`V` ends) · `*` select cursor node's subtree · `ga` select all visible · `gi` invert (within visible) · `Esc` (on tree, no mode active) clear selection.
- `:select QUERY` select all nodes matching a query (§10) — adds to selection; `:select! QUERY` replaces.
- When a bulk action runs and the selection is non-empty, it applies to the selection; otherwise to the cursor node.
- If both a node and its descendant are selected, bulk move/delete/clone acts on the ancestor only (descendants come along).

---

## 9. Search & pickers

### 9.1 Incremental search (`/`, `?` backwards)

- Non-fuzzy, case-insensitive **substring** match on **node names only** (v1).
- Matches as you type: cursor jumps to the next match (expanding ancestors as needed); `Enter` accepts, `Esc` restores the previous cursor. `n`/`N` next/previous match.
- Searches the whole tree (respecting hoist), not just visible rows.

### 9.2 Fuzzy finder (`Ctrl-p`)

Separate function: fuzzy match against full node **path** (`Projects/Acme/Invoice 3`), ranked; `Enter` jumps.

### 9.3 Node pickers

Every place that asks for a node (link fields, `M` move-to, bookmarks, import target) uses the picker:
- Incremental substring search on names by default, results shown with paths; `Ctrl-f` switches the picker to fuzzy-path mode and back.
- Picker excludes invalid targets (e.g. a node's own descendants for a move).

---

## 10. Query language (saved searches, `:select`, search results)

Space-separated terms, all ANDed. `-` prefix negates a term. Values with spaces are quoted.

| Term | Meaning |
|---|---|
| `#tag` | has tag; `#a/*` matches `#a` and nested |
| `type:Name` | type is Name or a subtype of it |
| `name:text` | name contains text (case-insensitive) |
| `notes:text` | notes contain text |
| `under:"path or name"` | is a descendant of that node |
| `has:field` | has a field of that name with a value |
| `field=value`, `!=`, `<`, `<=`, `>`, `>=` | typed compare (numbers, dates, currency amount) |
| `field~text` | field contains text |
| `is:trashed` | only in Trash screen queries |
| bare word | name contains word (case-insensitive) |

`OR` / grouping are out of scope for v1. `/` is unaffected (names only).
For currency fields, `amount>50` compares amounts in any currency; `"amount>50 AUD"` only matches AUD values.

---

## 11. Editing operations

All operations are undoable (§12) and act on selection-or-cursor where it makes sense.

| Operation | Notes |
|---|---|
| Add sibling below/above, add child | Enters name edit; `Esc` on empty name cancels creation. |
| Rename | Inline. |
| Edit whole node | `ctrl+g` (tree or details) opens one plain-text document — `Name:` and `Tags:` header lines, an `@@@ notes` section and an `@@@ field: NAME` section per string/text/url field — in `$EDITOR`. Saving applies everything as one undo step; an empty field section clears the field. If anything is invalid the editor reopens with `# ERROR:` lines on top and the user's edits kept; quitting without changes cancels. |
| Edit notes | `E` opens notes in `$VISUAL` → `$EDITOR` → `vi` (config overrides). App suspends, resumes, saves on editor exit if changed. |
| Change type | `:type NAME` or `T` (type picker). |
| Move up/down among siblings | `K`/`J` |
| Indent / outdent | `>` / `<` |
| **Bulk move** | `x` cut then `p`/`P`/`gP` paste as sibling below/above/child of cursor; or `M` move-to via picker. Order of moved nodes preserved. |
| **Bulk delete** | `dd` (or `d` in visual mode) → moves to Trash (soft delete, no confirmation; undoable with `u` or pasteable back). |
| **Clone** | `Y` yank then `p`/`P`/`gP` → deep clone (node + subtree, fields, manual tags). `:clone shallow` clones the node only. Clones get new timestamps; name unchanged. |
| Sort children | `:sort name|type|created|modified|FIELD [desc]` — reorders the cursor node's children. |
| Fold | `za` toggle, `zo`/`zc` open/close, `zR`/`zM` open/close all; state persisted. |
| Hoist | `gh` hoist cursor node (acts as root, breadcrumb shown); `gu` un-hoist one level. Session-only. |
| Bookmarks | `m{a-z}` set lettered bookmark; `'{a-z}` jump; `:bookmark NAME` named bookmark; `:bookmarks` list. Stored in SQLite. |
| Jump history | `Ctrl-o` back, `Tab` forward (session-only). |
| Manual tags | `#` on cursor opens tag editor (add/remove manual tags, with autocomplete from existing tags). |

### 11.1 Trash

- Delete marks the top-most selected nodes with `deleted_at` and a shared `deleted_batch`; descendants are hidden with them.
- Trash screen lists batches/subtrees. **Restore** returns nodes to original parent/position; if the original parent is gone or trashed, to top level (user informed).
- **Purge** (single item) and **Empty trash** hard-delete, with confirmation. Purge is undoable: the undo entry stores a full snapshot of the purged rows.

### 11.2 Clipboard

- `Y` additionally copies the yanked subtree(s) to the **system clipboard** as indented plain text (2 spaces per level, `- ` bullet-free, one node name per line).
- `gp` pastes system-clipboard text as new nodes under the cursor, using indentation to build hierarchy (tabs or consistent spaces), parsing hashtags.
- `:yank path` / `:yank name` copies the cursor node's path / name.
- Implementation: write via Textual's OSC 52 support plus `wl-copy` / `xclip` / `xsel` if available; read via `wl-paste` / `xclip` / `xsel`. Fail with a status message if none work.

---

## 12. Undo / redo

- Every user action is one **undo group** (bulk ops = one group), recorded in `undo_entry` in the **same SQLite transaction** as the change itself, as forward + inverse primitive ops.
- `u` undo, `Ctrl-r` redo; a new action after undo discards the redo branch.
- **Persists across sessions.** Depth limited by config `undo_depth` (default 1000 groups); oldest pruned.
- `:undo clear` (with confirmation) empties history. Undo history screen (`:undolist`) shows labelled groups and can undo/redo to any point.
- **Event log** (`event_log` / `event_log_node`, schema v8): append-only, cross-session compact log of every action (including undo/redo and whole-DB snapshots), never auto-pruned and unaffected by `:undo clear`. Viewable in TUI (`g l`, `:log [here]`, Details `L`) and web (History page + collapsible Event log on Node Details via `GET /api/events`).
- Covers everything that mutates the file: nodes, notes, fields, field defs, types, tags, bookmarks, saved searches, trash, purge, import, tag rename. Not covered: fold state, hoist, cursor, selection.

---

## 13. Preferences (global JSON)

Location: `$XDG_CONFIG_HOME/treenode/config.json` (default `~/.config/treenode/config.json`). Created with defaults on first run; user-edited by hand; invalid values fall back to defaults with a status warning. Not per-database.

```json
{
  "editor": null,
  "undo_depth": 1000,
  "backup": { "enabled": true, "keep": 5 },
  "default_currency": "AUD",
  "date_format": "%Y-%m-%d",
  "datetime_format": "%Y-%m-%d %H:%M",
  "tree": { "show_tags": true, "row_fields": [], "indent": 2 },
  "keybindings": { "move_down": ["j", "down"], "...": "..." }
}
```

Web app toasts: every toast has an id (`src/treenode/web/toasts.json`, id →
example message, shared with `frontend/src/lib/toasts.ts`).
`~/.config/treenode/web-toasts.json` (`treenode-web --toasts-file`) holds
`{"id": {"on": bool, "example": "…"}}` per toast, in sections (messages,
errors, can't-do-that, from the registry's `kind`) under whole-line `//`
comments that the reader skips; treenode-web creates it and
brings it up to date at startup (new toasts added as on, choices kept,
examples refreshed, unknown ids kept and reported, unreadable file left alone)
and passes the ids switched off to every page as `data-toasts-off`.

Every action has a stable id; `keybindings` maps action id → list of keys, overriding defaults.

---

## 14. Default keymap (vim-style)

| Keys | Action |
|---|---|
| `j`/`k`, `↓`/`↑` | cursor down/up |
| `h`/`l`, `←`/`→` | collapse or go to parent / expand or go to first child |
| `gg` / `G` | top / bottom |
| `Ctrl-d` / `Ctrl-u` | half page down/up |
| `/` `?` `n` `N` | incremental name search |
| `Ctrl-p` | fuzzy finder |
| `:` | command palette / command line |
| `o` / `O` / `a` | add sibling below / above / child |
| `i`, `Enter` | rename |
| `e` | details screen |
| `ctrl+g` | edit name, manual tags, notes and string/text/url fields together in `$EDITOR` (tree and details) |
| `E` | notes in `$EDITOR` |
| `T` | change type |
| `#` | edit manual tags |
| `Space` `V` `*` `ga` `gi` `Esc` | selection (§8) |
| `dd` (`d` in visual) | delete to trash |
| `x` / `Y` / `p` / `P` / `gP` | cut / yank / paste sibling below / paste sibling above / paste child |
| `gp` | paste clipboard text as nodes |
| `M` | move to (picker) |
| `J` / `K` | move down / up among siblings |
| `>` / `<` | indent / outdent |
| `za` `zo` `zc` `zR` `zM` | folding |
| `gh` / `gu` | hoist / un-hoist |
| `m{a-z}` / `'{a-z}` or `` `{a-z} `` | set / jump to mark (vim marks; stored as lettered bookmarks) |
| `Ctrl-o` / `Tab` | jump back / forward |
| `gd` / `gx` | follow link field / open url field (in details) |
| `gt` | toggle node tree ↔ type tree |
| `u` / `Ctrl-r` | undo / redo |
| `F1`, `:help` | help |
| `q`, `Esc` | back (on main tree `:q` quits) |

### 14.1 Commands (`:`)

`:q`, `:new TYPE`, `:type NAME`, `:types`, `:tags`, `:trash`, `:bookmarks`, `:bookmark NAME`, `:searches`, `:search save NAME QUERY`, `:search QUERY`, `:select[!] QUERY`, `:sort ...`, `:clone shallow`, `:yank path|name`, `:hoist`, `:undo clear`, `:undolist`, `:log [here]`, `:import [FMT] PATH [--child|--below|--above|--top] [--merge] [--merge-key FIELD]`, `:export [FMT] PATH [--subtree]`, `:check [--repair]`, `:backup`, `:help`.
(Changes are written immediately; there is no `:w`.)

---

## 15. Tag browser

- Lists all effective tags with node counts, nested tags shown hierarchically.
- Incremental filter; `Enter` → search results for that tag.
- **Rename** `r`: rewrites the tag everywhere — manual tags, type default tags, and occurrences in source text (name, notes, string/text/url fields; case-insensitive whole-tag match). If the new name already exists, it's a **merge**. Nested tags follow (`#work/x` → `#job/x`). One undo group.

---

## 16. Import / export

Commands `:import FMT PATH` (into cursor node as children, or top level if `--top`) and `:export FMT PATH [--subtree]` (default whole tree).

| Format | Export | Import | Fidelity |
|---|---|---|---|
| `json` | ✓ | ✓ | Full: nodes, types, field defs, values, tags, notes, bookmarks, saved searches. Types matched by name on import; missing types created. |
| `opml` | ✓ | ✓ | Names, notes (`_note`), type and tags as attributes |
| `md` | ✓ | ✓ | Nested bullet list; notes as indented paragraphs |
| `csv` | ✓ | ✓ | One row per node: `id, parent_id, path, name, type, tags, notes, <field columns…>`; import uses `id`/`parent_id` when present, else `path` (`/`-separated, `\/` escapes a slash in a name). Unknown field columns become ad-hoc string fields; a bad value aborts the whole import. |
| `txt` | ✓ | ✓ | Indented names (same as clipboard format) |

Imports are one undo group.

---

## 17. Safety & maintenance

- **Startup backup**: before opening (non-readonly), copy the file using SQLite's backup API to `PATH.db.bak-YYYYmmdd-HHMMSS`; keep the newest `backup.keep`. `:backup` makes one on demand.
- **Integrity check** `:check`: node/type cycles, orphan parents, dangling field values/defs, broken link targets, tag cache vs re-parse mismatch, missing required values, position gaps/duplicates. `--repair` fixes what it safely can (orphans → top level, recompute tags, renumber positions) as one undo group.
- SQLite runs with `foreign_keys=ON`, WAL journal mode, and every user action in a single transaction.

---

## 18. Architecture

```
src/treenode/
  cli.py            # argument parsing, startup, backup
  config.py         # global JSON prefs
  db/
    schema.py       # DDL + migrations
    connection.py
  core/             # no Textual imports; fully unit-testable
    model.py        # dataclasses: Node, Type, FieldDef, FieldValue
    repo.py         # queries, in-memory index
    ops.py          # mutating operations → primitive ops + inverses
    undo.py         # undo groups, apply/revert, persistence
    tags.py         # hashtag parser + normalisation
    fields.py       # kinds, parse/format/validate, conversion
    types.py        # inheritance resolution
    query.py        # query language parser/evaluator
    rollup.py
    check.py
  io/               # json, opml, md, csv, txt import/export
  clipboard.py
  ui/
    app.py
    keymap.py       # action ids, default bindings, config overrides, multi-key sequences
    screens/        # one module per screen in §7
    widgets/        # tree view, status bar, picker list, field editors
tests/
  core/  io/  ui/
```

Rules: `core` never imports `ui`; all mutations go through `ops` so undo is guaranteed; UI only calls `ops`/`repo`.

### 18.1 Testing

- Unit tests for tag parsing (table in §4.1 as a parametrised test), field conversion/validation, inheritance, query language, every op's undo/redo round-trip (apply → undo must restore an identical DB dump), import/export round-trips.
- Pilot UI tests for key flows: create/rename/move/delete/undo, search, pickers, selection modes, trash restore.
- Performance test: generate 100k nodes; open, expand, search within targets.

---

## 19. Out of scope for v1 / future

- Type templates (name templates, child scaffolding); allowed child types per type.
- `OR` / grouping in queries; searching fields with `/`.
- Multi-parent / graph structures.

## 20. Implementation decisions (v1)

- **Dark only**: a single built-in dark theme on a pure black background; no theme switching (`theme` in old config files is ignored).

- **Simultaneous editing** (schema v2): several processes (TUI sessions, the web app) may edit one file at once. SQLite WAL mode with a 5 s busy timeout; every action runs in `BEGIN IMMEDIATE` and first rebuilds the in-memory index if another connection has committed (`PRAGMA data_version`), so operations validate against current data and stale ids fail cleanly. The TUI polls once a second and redraws when the file changed.
- **Undo is per session**: `undo_group.session` (`tui` for the TUI, `web:<cookie id>` for browser sessions). `u` only undoes your own actions; a new action only discards your own redo branch; `:undo clear` clears only your history. Before an undo/redo is applied, every touched row must still be as the action left (or found) it, re-inserted rows' references must still exist, deleted rows must have no new dependents, and afterwards the touched area is validated (no parent cycles, no attached trashed nodes, no values for fields a node no longer has); otherwise it is refused with "changed by another session since" and nothing changes. Sibling positions and fold state never count as conflicts: positions are renumbered after each undo/redo.
- Rename, add and other text entry happen on the bottom prompt line (vim command-line style) rather than inline in the row.
- Tree rows show manual and type tags; parsed tags are already visible in the name.
- `:` then Enter on an empty line does nothing.
- Imports tolerate a UTF-8 byte-order mark; trees up to 20k levels deep import/export.
- Float fields reject NaN/infinity; currency amounts are limited to < 1e30 and exponent forms are normalised.

## 21. Web UI

`treenode-web PATH.db [--host 127.0.0.1] [--port 8000] [--readonly]` (also `run_web.sh`): Starlette + Jinja2 + htmx + DaisyUI (`black` theme), assets vendored under `web/static` so it works offline. A separate process that edits the same file as any TUI sessions (§20).

- Layout: a single main pane (no split). It shows the tree; opening a node flips it to the node's details (and the toolbar flips it to trash, tags, types or history). Each view has its own URL (`home`, `home?hoist=ID`, `home?wrap=1`, `node/ID`, `trash`, …) pushed to browser history, so Back returns to the tree and reloading a view preserves hoist and wrap state; deleting the node being viewed returns to the tree. The top toolbar is icon-only (all databases, undo, redo, trash, tags, types, history; the database name returns to the tree) with tooltips. Deep link: `?node=ID`.
- Each browser gets a cookie session `web:<id>`: its own undo history, fold state (the TUI's fold state is not touched) and selection.
- Details: rename, change type, move up/down/indent/outdent, clone, delete, manual tags, notes, typed inputs for every field kind (date/datetime pickers, enum select, boolean toggle, link by path/name/#id), add/clear/delete/promote ad-hoc fields, add child/sibling, rollups.
- Tree: expand/collapse, expand/collapse all, checkbox selection, select by query; a selection bar fixed at the bottom with bulk delete, bulk move (incremental target search), change type, add a custom field (name, kind, optional value) to all selected (nodes already having that name are skipped), and delete a custom field from all selected (listing each custom field with how many selected nodes have it); a quick add-child bar under the toolbar when exactly one node is selected. TUI equivalent: `:field add NAME KIND [VALUE]`, `:field delete NAME`, `:field` (list).
- Search box: name substring, or `?query` in the §10 language; results reveal the node.
- Types panel: create types, add fields (required/default/enum), icon/colour/default tags, delete fields and types (nodes move to the parent type).
- Live updates: every mutation answers `HX-Trigger: changed`; a poll every 2 s compares `Store.version` and triggers `changed` when another session edited the file. The panel does not refresh while a form in it has unsaved typing.
- Security: listens on localhost by default (warning otherwise; there is no login). POSTs require the `HX-Request` header and a same-origin `Origin`/`Referer` (CSRF); templates autoescape; type colours are restricted before going into style attributes.

### 21.1 Several databases at subpaths; service deployment

- One `treenode-web` process serves many databases at once, each at `/<name>/` with its own Store, browser sessions and undo (`treenode.web.server`: a dispatcher in front of one web app per database). `/` lists them; `/static` is shared.
- `treenode-ctl add PATH [NAME] [--create] [--readonly]`, `treenode-ctl list`, `treenode-ctl remove NAME` (stdlib HTTP client; `--url`/`$TREENODE_WEB_URL`, `--token-file`; paths resolved by the caller). NAME defaults to the file name (sanitised); names are `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, not `admin`/`static`; a name or a file can only be mounted once. Removing a mapping closes the file and leaves it untouched.
- Admin API (JSON, `Authorization: Bearer <token>`; token in `~/.config/treenode/web-token`, created 0600; requests carrying proxy headers are refused): `GET /admin/mounts`, `POST /admin/mounts {"path", "name", "create", "readonly"}`, `DELETE /admin/mounts/<name>`. Opening validates the path (absolute, not a directory, exists unless `create`, a real treenode database).
- Mappings are saved in `~/.config/treenode/web-mounts.json` and restored on start; a mapping whose file can't be opened stays listed with its error (its pages answer 503) until removed. `treenode-web PATH` also mounts PATH unless that file is already mounted.
- Open pages of a removed database reload (poll gets `HX-Refresh`) and land on the list with a notice.
- Path prefix: page URLs are relative to `<base href="{prefix}/{name}/">`; prefix from `X-Forwarded-Prefix` (validated) or `--root-path`; each database's session cookie is scoped to its subpath. `/name` redirects to `/name/`.
- `deploy/`: systemd unit (User=mbaily, 127.0.0.1:3109, `--root-path /treenode_web`), Caddy snippet for `/treenode_web` (redir, `handle_path`, `basic_auth` from `/etc/caddy/treenode-users`, `/admin` → 404, `X-Forwarded-Prefix`), `install.sh`.

## 22. Open points (decide during implementation unless the user objects)

- Default type for new nodes is always `Node`; consider "same type as sibling" later.
