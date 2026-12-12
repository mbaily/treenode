# TUI gaps compared with the web app

This review describes v0.1.43 (`6ca157a`, SQLite schema 17) before the fixes, focusing on changes since the desktop sync work in `8402d9d`. Line references refer to that revision.

**Implementation status** — The three priority desktop sync fixes below are implemented, along with [Batch Planner, pinned searches and favourite lists](USER_GUIDE.md). The changes also cover open screens following remapped IDs, live query results, event jumps, queued full syncs and Planner recovery. Upgrade both the desktop and the Python server for the import and conflict fixes.

**Still open** — Remote read-only handling, compatibility for older desktops, server event history, spoken-text preview and query completion remain follow-up work. The new import mappings apply to desktop-originated imports. Browser paste behaviour is unchanged.

## Sync defects to fix first

These examples use a writable desktop replica of a server database. The results below came from disposable SQLite databases using the real replica and server operations with an in-process transport.

### 1. An offline saved-search edit can overwrite a newer query or redirect a later deletion

* Start with a search called Work. Edit its query offline using `:searches` → `e`. Make a newer query edit on the web and sync. The older query won with zero conflicts.
* Repeat with a web rename instead of a query edit. Sync created a second search under the old name and recorded a mapping from permanent ID 1 to permanent ID 2. Deleting ID 1 from this replica then deleted ID 2 on the server. The replica showed neither search while the server retained ID 1.
* Even a mapping from 1 to itself makes the replica delete its local row as a duplicate. Dropping the pull after a successful push left both an edited search and a re-saved voice readout missing locally until the next full pull.

The [TUI editor](../src/treenode/ui/screens/lists.py#L553) calls [save by name](../src/treenode/core/ops.py#L1680). The [server save handler](../src/treenode/core/sync.py#L1295) skips the timestamp check used by `saved_search.update`. It also records positive IDs as temporary. The [replica collision handler](../src/treenode/core/remote_sync.py#L810) assumes mapped IDs are distinct.

Use the ID-based update for edits, apply last-write-wins checks to same-name saves, and reject permanent IDs as mapping sources. Ignore existing positive mappings during resolution and handle identity mappings safely. Cover [voice saves](../src/treenode/core/sync.py#L1381) too. Reusing a name through the operation behind `:voice add` reproduced the stale overwrite. Editing through `:voices` → `e` correctly logged a conflict.

### 2. Edits to freshly pasted nodes can fail on first sync

Paste an outline containing a parent and a checkbox child. Before syncing, star the parent and edit the child's notes. The server accepted the paste and rejected both edits with `unmapped temporary node id`. The full pull removed the star and note from the visible tree. Both rejected operations appeared in `:conflicts`. In a separate run, undoing just the paste after sync raised a conflict.

[Clipboard paste](../src/treenode/ui/screens/tree.py#L947) uses [the import operation](../src/treenode/io/__init__.py#L164). Neither [import nor web outline paste](../src/treenode/core/sync.py#L664) maps the new local IDs to the server's IDs. Return mappings for created descendants and field definitions as well as roots, following [clone](../src/treenode/core/sync.py#L793). Check subsequent edits, undo and retry after a lost response. Until fixed, sync after pasting and before editing the new rows.

### 3. A queued string can change during ID remapping

While a push creating node `-1` was in flight, set a separate string field to the literal `#-1`. The server assigned node ID 2. The next push wrote `#2` into the string on both copies without a conflict.

[Pending operation remapping](../src/treenode/core/remote_sync.py#L512) interprets the value as a link regardless of field kind. Match the [server's field rules](../src/treenode/core/sync.py#L1952) when rewriting pending and redo operations. Preserve ordinary strings, resolve node links, and rewrite only embedded wiki links in long text.

## Remaining replica issues

| Finding | Evidence and regression check |
| --- | --- |
| Open screens lose track of newly synced nodes | In Textual, Details closed when node `-1` became `1`. The [tree](../src/treenode/ui/screens/tree.py#L91) resolves IDs but [Details](../src/treenode/ui/screens/details.py#L88) dismisses on a missing ID. [Fill preview](../src/treenode/ui/screens/tree.py#L570) also retains IDs while waiting. Passing the pre-sync ID to Fill after sync raised `NotFoundError`. Resolve IDs before refreshing or committing. |
| Flat results become stale | With `:search Milk` open, rename Milk to Coffee remotely and add Milk 2. After sync the TUI still listed Coffee alone. [Results](../src/treenode/ui/screens/lists.py#L750) reuse the initial ID list, including for Select all. Re-run query-backed lists in their original scope and preserve fixed lists such as integrity-check results. |
| A read-only server can leave pending edits stuck | After the server switched to read-only and the replica pulled that flag, a local create succeeded. The server rejected the push and one edit stayed pending. [Store.action](../src/treenode/core/store.py#L521) checks local read-only mode. Surface the remote state, prevent new unsendable changes and keep pulls available. The [initial clone picker](../src/treenode/cli.py#L341) already handles the flag. |
| Older desktops can fail to clone a Planner database | The v0.1.37 client (schema 16) failed on a v17 snapshot containing a context with `table planner_context has no column named profile_id`. [Response compatibility](../src/treenode/web/app.py#L288) handles pre-favourite clients only. Update older desktops before syncing Planner data or return a clear upgrade message. |
| Event history differs across devices | A remote rename reached the tree but stayed absent from the replica's [local log](../src/treenode/ui/screens/lists.py#L976). The web client [fetches server events](../frontend/src/lib/client.ts#L294). Also, a local event kept `-1` in its node summary after the [index remap](../src/treenode/core/remote_sync.py#L785), breaking Enter to jump. Label local history, offer server history and resolve IDs on jump without rewriting append-only events. |
| A queued `:sync full` can become incremental | I paused a background pull and ran `:sync full`. Both requests went to `/api/sync/pull`. [A busy worker](../src/treenode/ui/app.py#L160) saves only a boolean. [The next pass](../src/treenode/ui/app.py#L287) drops both the full and manual flags. Preserve the full request and manual feedback for the next pass. |
| Planner recovery checks differ | [Web](../frontend/src/lib/sync.ts#L114) checks for leftover negative IDs in Planner state keys and session JSON. [Desktop](../src/treenode/core/remote_sync.py#L964) checks ordinary ID columns only. This is a defensive coverage gap. Normal Planner sync passed. |

## Missing or partial workflows

| Web feature | TUI today | Suggested scope |
| --- | --- | --- |
| [Batch Planner and profiles](../frontend/src/components/PlannerView.svelte) | No screen or command. An incremental pull of a profile, context, match mode and session produced the same plan on both stores. | Start with a profile picker, grouped stops, task completion, notes and jumps. Add context and rule editing, visit order, pauses and dismissals using the [existing evaluator](../src/treenode/core/planner.py#L955) and core operations. |
| [Pinned searches and List/Tree defaults](../frontend/src/components/BookmarksView.svelte#L242) | Both values synced. [Saved searches](../src/treenode/ui/screens/lists.py#L498) omit them and offer Enter for results or `f` for a tree filter. | Show and edit both flags via [existing operations](../src/treenode/core/ops.py#L1756). Honour the default from a shortcut while retaining explicit list and tree actions. |
| [Quick Todos](../frontend/src/components/TreeView.svelte#L1295) | Details `*` and `:favourite` sync the star. No favourite list or direct jump. | Add a picker for live favourites that opens a hoisted list ready for adding children. Reuse existing hoist and add commands. |
| [Voice preview](../src/treenode/ui/screens/lists.py#L641) | Readouts can be configured and pinned. Enter shows matching nodes without applying the word limit or tag cleanup to the preview. | Preview the [actual spoken text](../src/treenode/core/voice.py#L314). Speech playback is explicitly browser-specific. |
| [Query completion](../frontend/src/lib/domain/query_complete.ts) | Live filtering and query help exist. Tag editing has suggestions. Search and filter inputs lack context-sensitive completions. | Offer tag, type, path, field and operator suggestions. |

**Already covered** — date templates and child selectors, incomplete-item shortcuts, sibling clipboard placement and checkbox parsing, Fill move/copy, favourites, voice configuration, manual and automatic sync, conflict inspection, and undo/redo. A redo after another writer changed the same name correctly raised a conflict. Browser storage, service workers, touch controls and the Markdown toolbar are platform-specific. The TUI uses an external editor and has a Markdown reader.

**Review coverage** — add the failing scenarios above to [desktop sync tests](../tests/test_remote_sync.py). Include Planner profiles, sessions and voice readouts in the replica random walk. The [Planner tests](../tests/test_planner.py) exercise server operations directly, which skips the desktop outbox and UI refresh. The schema summary in [AGENTS.md](../AGENTS.md) still lists v15. [The current schema](../src/treenode/db/schema.py#L10) is v17.

**Verification limits** — small Python 3.14 and Textual examples, plus source and history review. The remote dev host timed out, so the full pytest, browser and fuzz suites were not run. Examples used disposable databases. No live databases were accessed.
