# Web UI labels for icon review

Check a box to mark a control for conversion. Each section links to its source.
Repeated labels have separate boxes for different controls. Labels that change
on the same control share a box. Braces mark variable text.

This list covers buttons, action links, toggles and expandable sections.
It skips icon-only controls, user content, query examples, form prompts and
dropdown options. The last section lists buttons drawn with text symbols.

## Tree

### [Main toolbar](../frontend/src/components/TreeView.svelte#L1426)

- [ ] `All` — select all visible rows
- [ ] `Inv` — invert the selection among visible rows
- [ ] `Sort` — open sorting options
- [ ] `Paste` — open the outline importer
- [ ] `Fields` — choose fields to display on rows
- [ ] `+Sel` — add query matches to the selection
- [ ] `=Sel` — replace the selection with query matches
- [ ] `Filter` — show query matches in the tree

### [Selection bar](../frontend/src/components/TreeView.svelte#L1741)

- [ ] `(top level)` — move destination
- [ ] `Move {count} node(s) to top level` / `Move {count} node(s) under {name}`
- [ ] `Subtree` — add descendants to the selection
- [ ] `Expand` — expand selected subtrees
- [ ] `Collapse` — collapse selected subtrees
- [ ] `Fill…` — preview and configure a series
- [ ] `Clone` — duplicate with children
- [ ] `Shallow` — duplicate without children
- [ ] `Copy txt` — copy subtrees as indented text
- [ ] `Sort` — open sorting options for the selected node
- [ ] `descending` — reverse the sort order
- [ ] `Sort` — apply the sort
- [ ] `Close` — dismiss sorting options
- [ ] `Tag` — apply tags to selected nodes
- [ ] `cancelled` — allow the cancelled state on a new checkbox field

### [Tree sorting and row fields](../frontend/src/components/TreeView.svelte#L1536)

- [ ] `descending` — reverse the sort order
- [ ] `Sort` — apply the sort
- [ ] `Close` — dismiss sorting options
- [ ] `Clear` — hide all inline fields
- [ ] `Done` — close the field picker

### [Paste outline](../frontend/src/components/TreeView.svelte#L1585)

- [ ] `as children of`
- [ ] `as siblings below`
- [ ] `as siblings above`
- [ ] `Paste as nodes`
- [ ] `Read clipboard`
- [ ] `Cancel`

### [Active filter](../frontend/src/components/TreeView.svelte#L1661)

- [ ] `Select all` — add all matches to the selection
- [ ] `Tags`
- [ ] `Clear`
- [ ] `Save filter`

### [Shortcuts and breadcrumbs](../frontend/src/components/TreeView.svelte#L1343)

- [ ] `Stop` — stop a pinned voice readout
- [ ] `Tree` — return to the root

### [Fill series dialog](../frontend/src/components/FillSeriesDialog.svelte#L138)

- [ ] `✕ Esc`
- [ ] `Next`
- [ ] `Today`
- [ ] `Up to today`
- [ ] `Carry over uncompleted children`
- [ ] `Move` — carry over the originals
- [ ] `Copy` — carry over copies
- [ ] `Add` — create the previewed nodes

## Node details and notes

### [Node actions](../frontend/src/components/NodeDetails.svelte#L781)

- [ ] `Tree` — breadcrumb
- [ ] `Rename`
- [ ] `Clone` — duplicate with children
- [ ] `Shallow clone` — duplicate without children
- [ ] `Copy txt`
- [ ] `Delete`
- [ ] `Save tags`

### [Notes](../frontend/src/components/NodeDetails.svelte#L901)

- [ ] `Reader`
- [ ] `Edit` / `Preview` — header toggle
- [ ] `Save notes`
- [ ] `Preview` — beside Save notes

### [Field values and definitions](../frontend/src/components/NodeDetails.svelte#L993)

- [ ] `Unchecked`
- [ ] `Checked`
- [ ] `Cancelled`
- [ ] `⊞ Open spreadsheet`
- [ ] `Reader` — text field
- [ ] `Edit` / `Preview` — text field
- [ ] `Save` — text field
- [ ] `Save` — other field values
- [ ] `open ↗` — external URL
- [ ] `clear`
- [ ] `move to node`
- [ ] `edit def`
- [ ] `promote to type`
- [ ] `delete field`
- [ ] `Promote` — confirm target type
- [ ] `Cancel` — dismiss promotion
- [ ] `req` — require a value
- [ ] `allow cancelled` — edit field
- [ ] `Save def`
- [ ] `allow cancelled` — new field
- [ ] `Add field`

### [Children and siblings](../frontend/src/components/NodeDetails.svelte#L1369)

- [ ] `Add child`
- [ ] `Add sibling`
- [ ] `desc` — descending order
- [ ] `Sort`

### [Subtree notes](../frontend/src/components/SubtreeNotesView.svelte#L229)

- [ ] `Done` — save and return to the summary
- [ ] `with notes only`
- [ ] `Edit all` — shown alongside a pencil icon
- [ ] `Back to the tree`

### [Markdown reader](../frontend/src/components/MarkdownReaderModal.svelte#L122)

- [ ] `TOC` — table of contents
- [ ] `Links`
- [ ] `✕ Close (Esc)`
- [ ] `? {link} ({count} matches)` — choose a link target
- [ ] `+ Create {link}` — create a missing target

### [Shared Markdown toolbar](../frontend/src/components/MarkdownToolbar.svelte#L38)

- [ ] `B` — bold
- [ ] `I` — italic
- [ ] `S` — strikethrough
- [ ] `H1` — heading 1
- [ ] `H2` — heading 2
- [ ] `H3` — heading 3
- [ ] `1.` — numbered list
- [ ] `Link`
- [ ] `Table`

## Search, bookmarks and tags

### [Search dropdown](../frontend/src/components/DbShell.svelte#L1105)

- [ ] `Tree` — filter by a saved search
- [ ] `Tags` — browse tags for a saved search
- [ ] `Filter tree` — use the current query
- [ ] `+Select` — add matches to the selection
- [ ] `Select only` — replace the selection
- [ ] `Tags` — browse tags for the current query
- [ ] `Full page`
- [ ] `Save search`
- [ ] `Query syntax help`

### [Search results page](../frontend/src/components/SearchResultsView.svelte#L190)

- [ ] `Filter tree`
- [ ] `Select all`
- [ ] `Save` — save the query
- [ ] `← Tree`

### [Bookmarks](../frontend/src/components/BookmarksView.svelte#L168)

- [ ] `Rename`
- [ ] `Save` — bookmark name
- [ ] `Key` — assign a jump shortcut
- [ ] `Set` — save the shortcut
- [ ] `Delete`

### [Saved searches](../frontend/src/components/BookmarksView.svelte#L247)

- [ ] `Tree` / `List` — switch the pinned shortcut's view
- [ ] `Page` — open full results
- [ ] `Run`
- [ ] `Filter tree`
- [ ] `Tags`
- [ ] `Select`
- [ ] `Delete`
- [ ] `Edit name / query`
- [ ] `Save` — update an existing search
- [ ] `Save search` — create a search
- [ ] `Query syntax help`

### [Tags](../frontend/src/components/TagsView.svelte#L210)

- [ ] `Clear` — remove the filter
- [ ] `Filter tree`
- [ ] `Show nodes`
- [ ] `Select matches`
- [ ] `Save filter`
- [ ] `Query syntax help`
- [ ] `Tree` — filter by one tag
- [ ] `Select` — select nodes carrying the tag
- [ ] `Rename`
- [ ] `nested` — include nested tags in a rename
- [ ] `Save`
- [ ] `Cancel`

## Spreadsheet

### [Navigation and toolbar](../frontend/src/components/SheetView.svelte#L1002)

- [ ] `Back to node details`
- [ ] `Back to tree`
- [ ] `Tree` — breadcrumb
- [ ] `↶ Undo`
- [ ] `↷ Redo`
- [ ] `+ Row ↑` — insert above
- [ ] `+ Row` — insert below
- [ ] `− Row` — delete row
- [ ] `+ Col ←` — insert to the left
- [ ] `+ Col` — insert to the right
- [ ] `− Col` — delete column
- [ ] `−W` — narrow column
- [ ] `Fit` — fit column to contents
- [ ] `+W` — widen column
- [ ] `+10 Rows`
- [ ] `+4 Cols`
- [ ] `Import CSV` — show import form
- [ ] `Export CSV`
- [ ] `CSV (fx)` — export formulas
- [ ] `⛶ Full screen` / `✕ Exit full screen`
- [ ] `← Details`
- [ ] `Import` — apply CSV
- [ ] `Cancel` — close import form
- [ ] `Set` — apply formula bar input

## Planner

### [Profiles, sessions and assignments](../frontend/src/components/PlannerView.svelte#L837)

- [ ] `Reorder`
- [ ] `New session`
- [ ] `Create` / `Save` — profile
- [ ] `Cancel` — profile
- [ ] `Apply` — scope query
- [ ] `Clear` — scope query
- [ ] `Pin` — context or bucket
- [ ] `Assign all` — group
- [ ] `Set` — individual assignment

### [Stops and items](../frontend/src/components/PlannerView.svelte#L1052)

- [ ] `Done here ✓` / `Still skipped ✓` — mark a stop visited
- [ ] `Pause` — grouped item
- [ ] `Done step ✓`
- [ ] `Undo step`
- [ ] `Unassign`
- [ ] `Pause` — individual item
- [ ] `Unmatched / Deferred`
- [ ] `Alternatives`
- [ ] `Pin` — alternative
- [ ] `Visited this session`
- [ ] `Undo` — visit
- [ ] `Paused & Hidden`
- [ ] `Resume` — paused item
- [ ] `Restore` — hidden item

### [Contexts and tag rules](../frontend/src/components/PlannerView.svelte#L1306)

- [ ] `Contexts & Tag Rules`
- [ ] `Save` — context
- [ ] `Cancel` — context
- [ ] `Pin` / `Pinned` — context
- [ ] `Add context`
- [ ] `Add rule`
- [ ] `Add alias`
- [ ] `Add flexible tag`
- [ ] `Mute tag`
- [ ] `Set prefix`
- [ ] `Inherit context tags from parent nodes (shadowed by child tags)`
- [ ] `Group inherited sibling items`

## Voice readouts

### [Individual readout](../frontend/src/components/VoiceView.svelte#L262)

- [ ] `All voice readouts`
- [ ] `← Tree`
- [ ] `Configure voice readouts`
- [ ] `Stop speaking`
- [ ] `Say now` / `Tap to Speak`
- [ ] `Open` — matching node
- [ ] `Spoken text & iOS shortcut URLs`
- [ ] `Copy` — browser URL
- [ ] `Copy` — iOS Shortcuts URL

### [Readout list and editor](../frontend/src/components/VoiceView.svelte#L388)

- [ ] `← Tree`
- [ ] `Stop`
- [ ] `Say now`
- [ ] `Open` — individual readout
- [ ] `Delete`
- [ ] `Preview & iOS Shortcut URLs`
- [ ] `Copy` — page URL
- [ ] `Copy` — iOS Shortcuts URL
- [ ] `Edit`
- [ ] `Skip #tags` — existing readout
- [ ] `Save`
- [ ] `Skip #tags` — new readout
- [ ] `Save readout`
- [ ] `Filter & date template syntax help`

## Types

### [Type actions](../frontend/src/components/TypesView.svelte#L241)

- [ ] `Create type`
- [ ] `{count} node(s)` — show nodes of this type
- [ ] `delete type`
- [ ] `Rename / move type`
- [ ] `Rename`
- [ ] `Move`
- [ ] `Save` — icon, colour and default tags

### [Type fields](../frontend/src/components/TypesView.svelte#L321)

- [ ] `edit`
- [ ] `delete`
- [ ] `required` — edit field
- [ ] `allow cancelled` — edit field
- [ ] `Save` — edit field
- [ ] `override` — inherited field
- [ ] `reset` — inherited field
- [ ] `required` — override
- [ ] `allow cancelled` — override
- [ ] `Save override`
- [ ] `required` — new field
- [ ] `allow cancelled` — new field
- [ ] `Add field`

## Versions, history and trash

### [Node branches](../frontend/src/components/NodeVersioningSection.svelte#L192)

- [ ] `Save` — branch name
- [ ] `Switch`
- [ ] `Diff`
- [ ] `Rename`
- [ ] `Promote`
- [ ] `Fork copy`
- [ ] `Delete`
- [ ] `New branch`
- [ ] `Diff pair`

### [Node snapshots](../frontend/src/components/NodeVersioningSection.svelte#L277)

- [ ] `Take snapshot`
- [ ] `Diff`
- [ ] `Restore`
- [ ] `To branch`
- [ ] `As copy`
- [ ] `Delete`
- [ ] `Create branch` — from snapshot
- [ ] `Cancel` — branch creation

### [Database snapshots](../frontend/src/components/SnapshotsView.svelte#L61)

- [ ] `← Tree`
- [ ] `Take DB snapshot`
- [ ] `Diff`
- [ ] `Restore`
- [ ] `Delete`

### [Diff viewer](../frontend/src/components/DiffView.svelte#L34)

- [ ] `✕ Close`

### [Node event log](../frontend/src/components/NodeEventLogSection.svelte#L58)

- [ ] `Event log`
- [ ] `Refresh`
- [ ] `Load older events` / `Loading…`

### [History and sync conflicts](../frontend/src/components/HistoryView.svelte#L74)

- [ ] `Notify on LWW conflict`
- [ ] `Clear log` — sync conflicts
- [ ] `All` — all event sources
- [ ] `TUI` — terminal events
- [ ] `Web` — browser events
- [ ] `Refresh`
- [ ] `Filter`
- [ ] `Clear` — event filter
- [ ] `Load older events` / `Loading…`
- [ ] `Clear history`
- [ ] `Jump here` — undo or redo to this point

### [Trash](../frontend/src/components/TrashView.svelte#L64)

- [ ] `Empty trash`
- [ ] `Restore`
- [ ] `Restore batch [{batch}]`
- [ ] `Purge`

## Databases, tools and navigation

### [Database picker](../frontend/src/components/MountsPage.svelte#L373)

- [ ] `Online` / `Cached` — offline cache toggle
- [ ] `Clear` — local cache
- [ ] `Import JSON`
- [ ] `Export JSON`
- [ ] `Delete` — browser database
- [ ] `Create local DB`
- [ ] `Reset` — local storage write statistics

### [Tools](../frontend/src/components/ToolsView.svelte#L296)

- [ ] `Settings`
- [ ] `← Tree`
- [ ] `Download export`
- [ ] `Load from file…`
- [ ] `Top level` — reset import destination
- [ ] `Import` / `Importing…`
- [ ] `Run check`
- [ ] `Repair fixable`
- [ ] `Back up now` / `Backing up…`

### [Settings](../frontend/src/components/SettingsView.svelte#L30)

- [ ] `← Tree`
- [ ] `Word wrap on by default`
- [ ] `Drag and drop rows`

### [Missing item](../frontend/src/components/GoneView.svelte#L18)

- [ ] `Back`
- [ ] `Back to the tree`

### [Keyboard shortcuts](../frontend/src/components/ShortcutsModal.svelte#L109)

- [ ] `✕ Esc`

### [App update](../frontend/src/App.svelte#L140)

- [ ] `Reload`

### [Signed out](../src/treenode/web/server.py#L514)

- [ ] `Sign in again`

## Text symbols

These controls use typed characters in place of an icon component.

### [Tree selection](../frontend/src/components/TreeView.svelte#L1801) and [rows](../frontend/src/components/TreeView.svelte#L2040)

- [ ] `⇤` — outdent selection
- [ ] `⇥` — indent selection
- [ ] `▾` / `▸` — collapse or expand a row
- [ ] `⊞` — open spreadsheet

### [Fill series](../frontend/src/components/FillSeriesDialog.svelte#L142)

- [ ] `−` — earlier
- [ ] `+` — later

### [Node details](../frontend/src/components/NodeDetails.svelte#L829)

- [ ] `↑` — move up
- [ ] `↓` — move down
- [ ] `⇤` — outdent
- [ ] `⇥` — indent
- [ ] `✕` — close the wiki link picker

### [Markdown toolbar](../frontend/src/components/MarkdownToolbar.svelte#L40)

- [ ] `` ` `` — inline code
- [ ] `•` — bullet list
- [ ] `[ ]` — task list
- [ ] `>` — blockquote
- [ ] `[[]]` — wiki link
- [ ] ```` ``` ```` — code block
- [ ] `---` — horizontal rule
- [ ] `⇥` — indent
- [ ] `⇤` — outdent

### [Bookmarks and saved searches](../frontend/src/components/BookmarksView.svelte#L153)

- [ ] `↑` — move bookmark up
- [ ] `↓` — move bookmark down
- [ ] `↑` — move saved search up
- [ ] `↓` — move saved search down

### [Tags](../frontend/src/components/TagsView.svelte#L319)

- [ ] `+` — include tag
- [ ] `−` — exclude tag

### [Planner](../frontend/src/components/PlannerView.svelte#L1071)

- [ ] `▾` / `▸` — collapse or expand a group
- [ ] `×` — hide grouped item
- [ ] `×` — hide individual item
- [ ] `×` — remove tag rule
- [ ] `×` — remove alias
- [ ] `×` — remove flexible tag

### [Voice readouts](../frontend/src/components/VoiceView.svelte#L464)

- [ ] `↑` — move up
- [ ] `↓` — move down

### [Types](../frontend/src/components/TypesView.svelte#L264)

- [ ] `↑` — move up
- [ ] `↓` — move down

### [History](../frontend/src/components/HistoryView.svelte#L150)

- [ ] `✕` — clear node filter
- [ ] `⌕` — filter events by node

### [Branches](../frontend/src/components/NodeVersioningSection.svelte#L193)

- [ ] `✕` — cancel rename

### [Database toolbar](../frontend/src/components/DbShell.svelte#L1053)

- [ ] `⚠ {count}` — view sync conflicts

### [App update](../frontend/src/App.svelte#L145)

- [ ] `✕` — dismiss notification
