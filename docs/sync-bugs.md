# Sync bug log

Record each reproducible failure with a stable ID, date or release, affected clients, trigger, cause, fix and regression test. Reuse the pattern names below to make repeated causes easy to find. Mark a fix as released only after deployment. The initial history is a selection from commits and regression tests.

## Patterns to watch

| Pattern | Examples | Next test to try |
| --- | --- | --- |
| Identity | S01, S05, S07, S08, S09, S10, S13, S14, S15, S24, S25, S27, S29, S33, S41, S46, S50, S51, S52 | Rename, delete and recreate the target while a client is offline. Check the final target ID as well as agreement between replicas. When the server merges a create into an existing row, queue a rename or delete of the new row. Relative ops ("under the previous sibling", "after its parent", "at index 2") pick their target on the server at replay: add, remove or move a sibling first. Send an anchor (`parent_ids`, `before_id`, `next_id`) and keep the old form as fallback. |
| Ordering | S02, S03, S04, S06, S16, S17, S18, S19, S22, S26, S28, S30, S31, S35, S38, S39, S40, S43, S44, S45, S47, S48, S49, S53, S54 | Pause at a read, write or response. Let a second writer finish, then resume the first. Look for handlers that act on every matching row (tag rename, sort, empty trash, snapshot restore, field delete) rather than on named fields: each row they touch needs its own LWW check. Deletes cascade too: check what hangs off the target (nodes of a type, children of a trashed node, values and subtype overrides of a field, contexts and state of a planner profile). Only stamp what somebody chose: rows renumbered to make room are not edits. Run the devices with clocks minutes apart, and set one back while its queue is full. Also check tables with no LWW key at all (S26: `node_branch`). |
| Representation | S07, S11, S12, S20, S21, S32, S36, S37, S42 | Compare the local row, queued payload and server row using different time zones, Unicode and nested references. Include a client whose clock is wrong: every timestamp the server stores (rows and LWW) should use the same bounds. |
| Poison op | S23, S34, S55 | Send a payload with a missing ID, `null` number or wrong type. Include values SQLite cannot store, columns from a newer schema and very deep nesting. One bad op must fail alone; the rest of the batch and later pushes must still apply. |

A client and server can agree on the wrong result. For example, both can finish with a link to the replacement node in S08. Assert what the user selected before disconnecting.

## 2026-12-22 · Unreleased

### S48 · Ordering · An edit could lose to the older edit it replaced

Device clocks differ. A phone running three minutes fast renamed a node. A TUI replica or cached browser pulled that name and renamed the node again, but stamped the edit with its own slower clock, so the server rejected it as stale. The same happened within one queue when a device's clock was set back between two offline edits.

Clients now stamp edits after the newest edit they have pulled. The value survives a restart (`remote_clock` in the replica's `meta`, `clock` in the browser's `_state` record). Pulls carry the server's clock as `now`, so clients can ignore stamps more than five minutes ahead of it, such as those left by S32. The server also keeps the operations in each push in order, whatever their timestamps say.

See `test_replica_edit_wins_over_the_edit_it_replaced` in [test_remote_sync.py](../tests/test_remote_sync.py), `test_later_queued_edit_wins_after_clock_was_set_back` in [test_sync.py](../tests/test_sync.py) and “stamps an edit after the one it replaces” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S49 · Ordering · Adding or moving one entry blocked edits to its siblings

Inserting, moving or trashing a node renumbers its siblings, and each renumbered row received a new position timestamp. An older offline move of any of those siblings was then skipped, even into another folder. Bookmarks, saved searches, readouts and Planner contexts have one timestamp per row, so reordering one entry also blocked an offline rename of the entries it crossed.

Rows that only make room no longer receive a timestamp. Sorting still stamps every row it places. Reordering a flat list stamps `<key>:position`, separate from the row's other edits.

See `test_making_room_for_a_sibling_does_not_block_older_moves`, `test_move_places_every_selected_node_even_one_already_there` and `test_list_reorder_keeps_its_neighbour_and_does_not_block_edits` in [test_sync.py](../tests/test_sync.py).

### S50 · Identity · Deleting a merged search, readout or Planner context removed another writer's row

S24 and S33 covered types and Planner profiles. Saved searches, voice readouts and Planner contexts also merge by name, but a queued rename or delete, or a TUI undo, still changed the other writer's row. They now follow the same rules: the receipt reports the merge, queued edits keep their temporary target and the replica retires the unsafe undo group.

See `test_merged_named_save_cannot_rename_or_delete_other_writers_row` in [test_sync.py](../tests/test_sync.py) and `test_replica_delete_or_undo_cannot_remove_merged_search` in [test_remote_sync.py](../tests/test_remote_sync.py).

### S51 · Identity · Reordering types and lists could cross the wrong entry

S46 fixed this for nodes. Types, bookmarks, saved searches, readouts and Planner contexts still sent only a direction or an index, so an entry inserted by another writer changed where the moved one landed. Clients now send the entry that should follow it (`next_id`, or `null` for last). The server uses the old form if that entry is gone or the client is older.

See `test_type_reorder_keeps_its_neighbour` in [test_sync.py](../tests/test_sync.py), `test_replica_reorder_and_paste_keep_their_neighbours` in [test_remote_sync.py](../tests/test_remote_sync.py) and “queues the neighbour” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S52 · Identity · A paste beside a removed node left its folder

Pasting or importing above or below a node that another writer had trashed put the text beside the parent folder, or at the top level from a browser. Clients now send the destination parent and the server appends there.

See `test_paste_below_a_vanished_sibling_stays_under_its_parent` in [test_sync.py](../tests/test_sync.py) and “queues the parent of a paste” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S53 · Ordering · Redoing a trash took newer children with it

S30 made `node.trash` keep a folder that had gained newer children. Undo and redo on a TUI replica replay row changes instead and skipped that check. Replays now make it too. They also check the timestamp of a renamed branch, which was never compared.

See `test_replayed_trash_keeps_nodes_added_since` and `test_stale_replay_keeps_newer_branch_edit` in [test_sync.py](../tests/test_sync.py).

### S54 · Ordering · A stale type delete cleared a newer default child type

Deleting a type also clears it from every type that uses it as the default child type. An older offline delete undid a newer choice. The delete is now skipped, as for newer nodes, fields and subtypes.

See `test_stale_type_delete_keeps_newer_child_type_choice` in [test_sync.py](../tests/test_sync.py).

### S55 · Poison op · Unstorable values and deep queries failed the whole push

A list or object where SQLite expects text, a column from a newer schema in a replay, or a query or regular expression nested too deeply raised an error the server did not treat as the operation's own. The request failed and the queue could never drain. These now fail only their operation. A locked database or full disk still fails the request, so the queue is kept for a retry.

See `test_unstorable_value_or_deep_query_fails_only_its_op` and `test_busy_database_is_not_recorded_as_an_op_error` in [test_sync.py](../tests/test_sync.py).

## 2026-12-17 · v0.1.61

### S40 · Ordering · Outdenting siblings could reverse them on sync

Both the TUI replica and browser put A, B and C after their parent. The server tried to place A before B while B was still a child. It now places the last sibling first, matching the local operation, and preserves modification times when replaying indentation changes. Browsers send only the roots that actually moved.

See `test_replica_outdent_keeps_sibling_order` in [test_remote_sync.py](../tests/test_remote_sync.py), with and without a following sibling.

### S41 · Identity · A new child could change type and lose a field value

A TUI replica or browser created a child using its parent's default and edited a field on that type. If another writer changed the default before the push, the server chose the new type and could skip the field edit. Both clients now send the type chosen at creation, including temporary IDs.

See `test_replica_new_child_keeps_chosen_default_type` in [test_remote_sync.py](../tests/test_remote_sync.py) and “queues the actual child type” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S42 · Representation · Field sorting failed for mixed values and Unicode names

Sorting siblings by a field containing both numbers and text raised a Python comparison error. SQLite also missed field names that matched by Unicode case folding. Both engines now put numbers before text in ascending order, reverse those groups for descending order and leave missing values last. Browser name searches also use Python case folding.

See `test_mixed_field_sort_matches_browser` in [test_sync.py](../tests/test_sync.py) and “sorts mixed values” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S43 · Ordering · Jumping back in history could hide a newer remote edit

After a pull and more offline edits, jumping to the last pre-pull entry restored its old snapshot while retaining the newer sync cursor. Browser undo now restores the snapshot immediately before the first edit being undone, which has passed the same freshness checks as the rest of the undo range.

See “undoTo keeps other-device edits” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S44 · Ordering · A lost history reply could report the wrong outcome

The online and cached browsers fell back to local history after losing a server reply, even if the server had already committed the change. The browser now retries once with the same operation ID. If it still cannot confirm the result, it reports the failure and leaves local history alone.

See “retries a lost server undo reply” and “reports an unconfirmed history operation” in [sync.test.ts](../frontend/src/lib/sync.test.ts), plus `test_retried_browser_undo_returns_receipt_once` in [test_sync.py](../tests/test_sync.py).

### S45 · Ordering · Undo could reverse the previous edit during a save

A browser edit was visible before it entered history. Undo during that interval could restore the wrong snapshot and leave the newer operation queued. All browser modes now guard history changes until pending edits finish.

See “undo while a new edit is being saved” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S46 · Identity · A sibling move could cross the wrong node

A TUI shift of two positions replayed as one. Another writer inserting a sibling could also change which node a shift crossed. TUI replicas and browsers now send the actual moved roots, their parents and the following siblings. The server checks those targets and retains relative replay for older clients. Browsers also skip blocked moves that previously created undo entries and could take effect on reconnect.

See `test_replica_shift_keeps_sibling_target` in [test_remote_sync.py](../tests/test_remote_sync.py) and “queues only actual shifts” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S47 · Ordering · The last cancelled offline edit could return on reload

Undo emptied the cached browser's in-memory queue, so the save was deferred as if everything were on the server. Losing the tab before that save left the cancelled edit in IndexedDB, ready to push. Local history changes now flush the updated queue and tables before returning.

See “durably cancels the last offline edit” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

## 2026-12-17 · v0.1.60

### S33 · Identity · A split push or TUI undo could change another writer's type or Planner profile

Two devices created the same name. S24 protected edits addressed to the temporary ID, but both clients rewrote that ID in edits queued during the first push. A later delete then targeted the other writer's permanent row. Style, default child type and ordering edits also bypassed S24. On a TUI replica, undo could delete the row even after a full pull if its contents matched the local creation.

Both clients now keep the temporary target on queued type and profile edits. References such as a node's type still remap. The server guards all direct type edits, reports merged creates in the receipt and rejects undo patches targeting the merged row. The replica retires unsafe undo groups when it commits that receipt.

Tests include `test_replica_edits_during_merged_create_push` and `test_replica_undo_cannot_delete_merged_create` in [test_remote_sync.py](../tests/test_remote_sync.py), `test_merged_type_keeps_style_order_and_child_type` in [test_sync.py](../tests/test_sync.py) and “keeps the original target” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S34 · Poison op · A malformed timestamp or ID could block the queue

Timestamp conversion ran outside per-op error handling. An invalid JSON type or an offset crossing year 1 could abort the request. An oversized integer could also overflow SQLite, and a fractional temporary ID produced an ID map both clients rejected. The server now handles conversion and overflow per operation and validates temporary mapping keys before committing. Valid edits still apply and retries return the saved receipts.

See `test_malformed_timestamp_or_id_does_not_block_batch` in [test_sync.py](../tests/test_sync.py).

### S35 · Ordering · Browser undo could remove a push before its receipt arrived

Both browser modes allowed local undo after capturing a batch but before obtaining the client ID, and again after receiving the HTTP headers while the response body was still loading. The server could commit an edit that appeared undone. The browser now protects the operation IDs from batch capture through receipt validation and releases them on every exit.

See “undo through receipt decoding” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S36 · Representation · A browser kept the previous server currency

Changing the mount's default currency left online and cached browsers using the old setting until a full pull. The server now includes the default on every delta, including empty polls. The browser updates its saved setting when the queue is empty. Edits already queued retain their original currency.

See `test_delta_includes_mount_currency` in [test_sync.py](../tests/test_sync.py) and “refreshes cached currency” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S37 · Representation · Changing field kind shifted existing times or calendar dates

S21 covered defaults and bounds. The server still converted existing values in its own time zone. Converting a Kathmandu date to midnight on a UTC server shifted the instant by 5 hours 45 minutes. Converting an instant to a date could lose a day.

Both clients send the resolved UTC instant or local date for each distinct source value. The server uses that result only for matching source text. Older payloads keep the previous conversion path.

See `test_browser_datetime_conversion_across_zones` in [test_headless_probe.py](../tests/test_headless_probe.py) and `test_replica_datetime_conversion_across_zones` in [test_remote_sync.py](../tests/test_remote_sync.py).

### S38 · Ordering · Concurrent field changes could discard a time or turn text into a link

An offline kind change checked only the field definition's timestamp and could truncate a newer datetime to a date. In the opposite order, a literal name or number entered in a string field could become a link if another device changed the field kind before replay.

The server now checks timestamps on the values before converting a field. Browser and TUI value edits carry their original kind through ID remapping. The server reports a conflict if the kind has changed.

See `test_stale_kind_change_cannot_discard_newer_time` in [test_sync.py](../tests/test_sync.py), `test_cached_literal_cannot_turn_into_a_link` in [test_headless_probe.py](../tests/test_headless_probe.py) and `test_replica_field_text_cannot_become_a_link_on_replay` in [test_remote_sync.py](../tests/test_remote_sync.py).

### S39 · Ordering · Two cached tabs could lose a first edit or an edit made during reload

Two tabs opened a mount before either had saved its initial snapshot. Each tab's first offline edit could replace the entire cache, including the other tab's queue. A second race occurred when S18 blocked an empty-queue save. Reloading IndexedDB could replace an edit made while the read was in progress.

The browser now saves the initial snapshot before initialization returns. After a blocked save it checks for pending edits and a newer save before adopting the loaded bundle. The normal incremental save appends the new operations.

See “keeps both first offline edits” and “keeps a new offline edit during the reload” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

## 2026-12-16 · v0.1.58

### S32 · Representation · A device with its clock set ahead blocked everyone else's edits

The server used an op's own timestamp as its LWW stamp, however far in the future. `row_stamp` already ignored a timestamp more than five minutes ahead of the server clock for the row itself, but `sync_lww` kept it. One edit from a phone with the wrong date (for example a year ahead) therefore won every later edit to that field from every other device, all skipped as stale, until real time caught up. The row and its LWW stamp also disagreed.

`apply_sync_ops` now applies the same bound to the LWW stamp (`LWW_CLOCK_AHEAD`, default `MAX_CLIENT_CLOCK_AHEAD`). An op stamped further ahead counts as made now on the server. Normal skew within five minutes is kept as sent. The test suite orders ops with fixed 2030s timestamps, so `conftest.py` switches the bound off. The regression test switches it back on.

Regression coverage is `test_far_future_op_timestamp_cannot_block_later_edits` in [test_sync.py](../tests/test_sync.py).

## 2026-12-16 · v0.1.57

### S31 · Ordering · Stale profile and type-field deletes took dependents added after them

S30 for two more cascading deletes. `planner_profile.delete` also deletes the profile's planner contexts and its saved planner config and session. A delete made offline removed a context, or planner settings, that another writer had added to the profile afterwards. Deleting a type field also deletes subtypes' overrides of it, but S28 checked only its values, so an override created or edited after the delete was lost.

`planner_profile.delete` is now skipped if any of the profile's contexts (`pc:`) or planner state (`ps:`, including profile 1's legacy keys) is newer. `field_def.delete` also checks `fdef:` of every override of the field.

Regression coverage is `test_stale_profile_and_type_field_delete_keep_newer_dependents` in [test_sync.py](../tests/test_sync.py).

## 2026-12-16 · v0.1.56

### S30 · Ordering · Stale type delete, trash and bulk field delete took rows added after them

These deletes cascade, but they checked LWW only on the row they target. A `type.delete` made offline retyped a node that another writer had given that type afterwards, and dropped a field added to the type afterwards. A `node.trash` of a folder made offline also trashed a note that another writer had created inside it afterwards. `field_def.bulk_delete` checked each field but deleted a value set on it after the delete (the S28 gap in the single delete).

`type.delete` is now skipped if any node of the type has a newer `type_id`, or any type field (`fdef:`), default tag (`ttag:`) or subtype `parent_id` is newer. `node.trash` keeps (with a warning) each root whose subtree has a node with a newer `parent_id`, meaning one created or moved in after the trash. The other roots are still trashed. `field_def.bulk_delete` also checks `fv:{node}:{field}` for each owner.

Regression coverage is `test_stale_type_delete_and_trash_keep_newer_members` in [test_sync.py](../tests/test_sync.py).

## 2026-12-16 · v0.1.55

### S28 · Ordering · Stale snapshot restores and field deletes wiped newer edits

Three more ops replace many rows at once and checked LWW for at most one key. A `node_snapshot.restore` made offline (in place, or onto a new branch) reverted names, notes, tags and values that another writer had changed in that subtree after the restore. A `db_snapshot.restore` discarded every edit made anywhere after it. A `field_def.delete` checked `fdef:{id}` but also deleted values that another writer had set after it.

`node_snapshot.restore` (except `copy`, which only adds rows) is now skipped if any `node:`, `fv:` or `ntag:` key of the node or a descendant is newer than the op. `db_snapshot.restore` is skipped if any `sync_lww` entry is newer, and `field_def.delete` if any `fv:{node}:{field}` value of that field is. Newer restores and deletes still apply.

Regression coverage is `test_stale_restores_and_field_delete_keep_newer_edits` in [test_sync.py](../tests/test_sync.py).

### S29 · Identity · Offline clone and paste from trash landed beside the wrong sibling

The S27 cause in two more ops. `node.clone` (both clients) and `node.restore_to` (TUI paste from trash) sent a bare sibling index. They now send `before_id` too, and the server uses the same anchor rule as S27.

Regression coverage is `test_clone_and_restore_to_replay_at_the_clients_anchor` in [test_sync.py](../tests/test_sync.py) and “S27/S29: create, move, outdent and clone queue the sibling anchor…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

## 2026-12-16 · v0.1.54

### S27 · Identity · Offline create, move, fill series and outdent landed beside the wrong sibling

The same cause as S25, for positions. `node.create`, `node.move` and `node.fill_series` sent a bare index among the parent's children. If another writer had added or removed an earlier sibling, a node created "below B" offline ended up below C. `node.outdent` meant "after my current parent" and was resolved on the server, where another writer may already have moved the node or its parent. A node outdented from A could end up beside F, a node the user never saw it under.

Both clients now send the sibling the node ended up in front of. `before_id` goes with `node.create` / `node.move` / `node.fill_series` whenever a position is given (`null` means last). `node.outdent` gets per-node `parent_ids` and `before_ids`. Queued ops remap them like `ids`. The server places the node before that sibling if it is still a sibling there. Otherwise it uses the client's index, or for outdent the spot after the current parent. An outdent whose target parent is gone leaves the node in place with a warning. Ops queued by older clients behave as before.

Regression coverage is `test_create_move_and_outdent_replay_at_the_clients_anchor` in [test_sync.py](../tests/test_sync.py) (server and replica payloads) and “S27: create, move and outdent queue the sibling anchor…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

## 2026-12-16 · v0.1.53

### S25 · Identity · Offline indent landed under another writer's new node

`node.indent` carried only the node IDs. The server indented each node under its previous sibling at replay time. If another writer had inserted a sibling in between (or moved one), an indent made offline put the node under that sibling, a node the user never saw. Replicas and browsers agreed on this wrong parent after the next pull.

Both clients now send `parent_ids`, the parent each node went under locally, remapped along with `ids` in queued ops (`_remap_outbox_payload`, `remapOutbox`). The server indents normally when that parent is still the previous sibling. Otherwise it moves the node to the end of the chosen parent. If the parent is gone, or the move would create a cycle, it leaves the node in place with a warning. Ops queued by older clients without `parent_ids` behave as before.

Regression coverage is `test_indent_replays_under_the_parent_the_client_chose` in [test_sync.py](../tests/test_sync.py) and “S25: indent queues the chosen parents…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S26 · Ordering · Branch switch, promote, rename and delete had no LWW

`node_branch` rows had no `sync_lww` key. A `branch.switch` made offline reverted a newer switch by another writer, swapping the node's content back. A stale `branch.rename`, `branch.promote` or `branch.delete` also beat newer branch edits.

`Store` now stamps `br:{id}` on every `node_branch` change (including local TUI edits on the server). Delta pulls return it, and replicas remap it. `branch.switch` and `branch.promote` are skipped unless they win on every branch of the node. `branch.rename` and `branch.delete` check `br:{id}`, and switch and rename also claim the key when the value doesn't change.

Regression coverage is `test_stale_branch_switch_rename_and_delete_are_skipped` in [test_sync.py](../tests/test_sync.py).

## 2026-12-16 · v0.1.52

### S22 · Ordering · Stale `tag.rename`, `node.sort` and `field_def.promote` overwrote later edits

These three server handlers had no LWW check. A tag rename made offline at T2 and pushed after another writer tagged a node `#foo` at T3 renamed that new tag as well, and also rewrote `#foo` typed into a name, note or field after the rename. A sort made offline reordered children that another writer had placed after it. A promote of an ad-hoc field went ahead after another writer had renamed or retyped the field, promoting the new definition.

`tagops.rename_tag` now accepts an LWW predicate. The server renames each manual tag (`ntag:`), type default tag (`ttag:`), name or note (`node:{id}:name|notes`) and field value (`fv:`) only where the rename still wins. If it wins nowhere, the result is `lww_skipped`. `node.sort` is skipped if any child's `position` or `parent_id` is newer than the sort, and `field_def.promote` checks `fdef:{id}`. Browsers and replicas already request a full pull after `tag.rename`, `node.sort` and `field_def.promote`, so they take the server's result.

Regression coverage is `test_stale_tag_rename_and_sort_keep_newer_edits` and `test_stale_field_promote_is_skipped` in [test_sync.py](../tests/test_sync.py).

### S23 · Poison op · A malformed op failed the whole push and wedged the queue

`apply_sync_ops` turned only `TreenodeError` into a per-op error. A missing ID (`assert nid is not None`), a `null` delta (`int(None)`) or a non-numeric position raised `AssertionError`, `TypeError` or `ValueError`, and `/api/sync/push` returned HTTP 500. Ops earlier in the batch had committed, but the client got no receipts, kept the whole batch and retried it on every sync. Nothing queued after the bad op ever reached the server.

Those exceptions (and `KeyError`, `AttributeError`, `sqlite3.IntegrityError`) now roll back only that op and are saved as its `error` receipt, as domain errors already were. The client drops the op and pulls full state.

Regression coverage is `test_malformed_op_is_an_op_error_not_a_failed_push` in [test_sync.py](../tests/test_sync.py). It covers both `apply_sync_ops` and the HTTP endpoint.

### S24 · Identity · A create merged by name could rename or delete another writer's type or profile

`type.create` and `planner_profile.create` treat a same-named (case-insensitive) existing row as the one being created and bind the client's temporary ID to it. That keeps queued nodes, fields and contexts that refer to the new type or profile. But a queued `type.rename`, `type.move` or `type.delete` of that temporary ID, or `planner_profile.rename` or `planner_profile.delete`, then changed the other writer's row: deleting the type reassigned all their nodes.

The server now records such a merge under `sync_id_map` kind `type:adopted` / `planner_profile:adopted` for that client. Rename, move and delete ops that name the merged row by its temporary ID are `lww_skipped` ("merged into an existing type"). References still resolve to the merged row. The marker is not returned in `id_map`.

Regression coverage is `test_create_merged_by_name_cannot_rename_or_delete_other_writers_row` in [test_sync.py](../tests/test_sync.py).

## 2026-12-16 · v0.1.51

### S13 · Identity · Field collision, field promotion and browser named saves could retarget another row

Adding an ad-hoc field (`field_def.add`) or moving a field (`field_def.move_to_node`) onto a node that already inherited a same-named type field bound the client's temporary ID to the existing type field, so a follow-up edit or delete mutated or deleted the global type field across all nodes. Both `field_def.promote` emitters also omitted or nulled `type_id`, allowing a concurrent `node.change_type` to promote the field onto the wrong type. In the browser, `saveSearch`, `saveVoiceReadout` and `savePlannerContext` emitted `*.save` instead of `*.update` when editing an existing row (bypassing the server's permanent-ID check and resurrecting deleted rows), and `remapTables` did not deduplicate `type`, `field_def`, `bookmark`, `saved_search` or `voice_readout` on colliding ID maps.

The server now skips `field_def.add` when a field with that name already exists on the owner or its inherited chain, only records `field_def.move_to_node` `temp_id` when a new `field_def` row was inserted (and checks LWW on the moved field and value), both clients emit the resolved target `type_id` on `field_def.promote` and omit `temp_id` on `moveFieldToNode` when reusing a field, the browser emits `*.update` by ID when saving over an existing search/readout/context, and `remapTables` deduplicates all entity tables by primary key.

Regression coverage includes `test_field_def_add_and_move_do_not_bind_temp_id_to_inherited_or_existing_field` in [test_sync.py](../tests/test_sync.py), `test_replica_promote_field_keeps_original_type_and_datetime_kind_change_sends_utc` in [test_remote_sync.py](../tests/test_remote_sync.py), and “S13/S16: emptyTrash queues node.purge…” and “S13/S15: remaps snapshot payload…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S14 · Identity · Positional temp-ID misbinding on concurrent clone, series carry-over and branch fork

When cloning `[A, B]` after another writer trashed `A`, `node.clone`'s fallback `zip(temp_ids, new_ids)` lacked a length check and mapped `A`'s clone temp ID onto `B`'s clone. Equal-count child swaps in `node.clone`, `node.fill_series` carry-over and `branch.fork` could also pass length checks and bind descendant or field temp IDs onto swapped rows. Both TUI and browser now attach an insertion-order structure digest (`clone_digest`, `carry_digest`, `fork_digest`, reusing `import_inventory`) and the server verifies both counts and digests before recording multi-row temporary ID mappings.

Regression coverage is `test_clone_fill_series_and_fork_refuse_misbound_temp_ids_on_divergent_source` in [test_sync.py](../tests/test_sync.py).

### S15 · Identity · Unremapped temp IDs in kind-changed field values, snapshot payloads, imports, deleted-field undo and spaced wikilinks

Converting a `string` or `integer` field to `node_link` or `text` remapped `default_value` (S07) but left existing `field_value` rows holding `-1` or `[[#-1]]`. Snapshot payloads (`node_snapshot.payload`), imported outlines/documents (`node.import_text` / `node.paste_outline`), deleted `field_def` rows in TUI `undo_op`, and valid spaced or Markdown-table-escaped wikilinks (`[[ #-1 ]]`, `[[#-1\|Alias]]`) were also missed during remapping, while historical `string` undo patches could be misread as `node_link` rows after a kind change.

The server now remaps converted `field_value` rows on `field_def.update` and newly inserted rows after `node.import_text`/`node.paste_outline`; Python and browser both remap `node_snapshot.payload` recursively and match spaced and `\|`-escaped wikilinks; TUI `_remap_local_sqlite` scans `undo_op` for deleted `field_def` kinds and skips `node_link` rewriting when `value_num` is explicitly `None`.

Regression coverage includes `test_field_def_kind_change_remaps_existing_field_values_and_import_text_wikilinks` in [test_sync.py](../tests/test_sync.py), `test_replica_remap_snapshot_payload_and_deleted_field_undo_and_spaced_wikilinks` in [test_remote_sync.py](../tests/test_remote_sync.py), and “S13/S15: remaps snapshot payload…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S16 · Ordering · `trash.empty` purged newer trashed nodes and server LWW gaps let stale edits win

The browser emitted `trash.empty {}` instead of explicit `node.purge { ids }`, and the server purged all trashed items without checking `node:{id}:deleted_at` LWW, permanently deleting nodes trashed later by another device. Several other server handlers also missed LWW guards or claims: duplicate `node.trash`/`node.restore` did not claim LWW, `field_def.update` did not claim LWW on same-value writes, `type.delete` and `field_def.override` skipped LWW checks, `node.move`/`type.move` ignored `position` LWW, and `tx.replay` ignored `:purged` and pure-reorder `position` keys.

The browser now emits `node.purge` with explicit trashed root IDs, and the server checks LWW on `trash.empty`, `type.delete`, `field_def.override`, `node.move`/`type.move` position, and `tx.replay` (`:purged` and pure-reorder `position`), while claiming LWW on `field_def.update` and duplicate `node.trash`/`node.restore`.

Regression coverage is `test_trash_empty_lww_and_server_lww_guards` in [test_sync.py](../tests/test_sync.py) and “S13/S16: emptyTrash queues node.purge…” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S17 · Ordering · Browser local undo could drop an in-flight pushed op

Undoing an offline-queued edit locally while `POST /api/sync/push` for that op was already in flight removed the op from `engine.outbox` and restored the pre-edit snapshot, after which the server-committed op resurrected on the next pull. `SyncEngine._doSync()` now tracks active push op IDs in `inFlightPushIds` while `/api/sync/push` is in flight, and `TreenodeClient.localUndoBlocked()` refuses local undo for any op currently being pushed.

Regression coverage is “S17: blocks local undo for ops whose push is in flight” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S18 · Ordering · Multi-tab empty-outbox saves could overwrite another tab's queue and shared `client_id` hid `stale_base`

An idle or bootstrapping browser tab with an empty local outbox could write its IndexedDB bundle (`plan.replace` or updated `_state.seq`) over another tab's concurrently queued `_outbox` entries. On the server, two browser tabs sharing the same `localStorage` `client_id` bypassed `stale_base` because `sync_change.client_id IS NOT ?` excluded the sibling tab's changes.

`applyDbWrite()` now atomically checks `_outbox` count inside the single `readwrite` transaction when `requireEmptyOutbox` is set, aborting and reloading from IndexedDB if another tab queued ops. On the server, `apply_sync_ops` captures `pre_seq` before applying the batch and sets `stale_base` whenever `pre_seq > base_seq`.

Regression coverage is `test_stale_base_flags_same_client_id_concurrent_push` in [test_sync.py](../tests/test_sync.py) and “S18: empty-outbox persist does not wipe another tab concurrent IDB outbox” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S19 · Ordering · Concurrent TUI Phase 2 push could be overwritten by an in-flight Phase 3 pull

Two TUI processes sharing a replica file could race when Process 1 issued a Phase 3 `GET /api/sync/pull` before Process 2 committed a local edit and Phase 2 push. Because Phase 2 does not advance `remote_seq`, Process 1 saw `pending == 0` and an unchanged `remote_seq` and applied its pre-push pull over Process 2's remapped rows. Phase 2 now increments a `remote_sync_epoch` metadata counter inside its `BEGIN IMMEDIATE` transaction, and Phase 3 aborts if `remote_sync_epoch` changed while the pull was in flight.

Regression coverage is `test_replica_concurrent_phase2_push_aborts_stale_phase3_pull` in [test_remote_sync.py](../tests/test_remote_sync.py).

### S20 · Representation · Non-idempotent tag normalization rejected Turkish `#İstanbul` on push

Lowering `U+0130` (`İ`) produces `i\u0307` (containing combining mark `U+0307`, category `Mn`). Clients accepted `#İstanbul` locally and queued `i\u0307stanbul`, which the server then rejected because `\w` (Python) and `[\p{L}\p{N}_@/-]` (JS) excluded Unicode combining marks. Both `core/tags.py` and `domain/tags.ts` now allow Unicode combining marks (`Mn`/`Mc`/`Me` and `\p{M}`) in tag bodies, patterns and parsing so `normalize_tag` is idempotent and identical across Python and JavaScript.

Regression coverage is `test_turkish_dotted_i_tag_sync_roundtrip` in [test_sync.py](../tests/test_sync.py) and “S20/S21: matches Python on Turkish dotted I tags…” in [parity.test.ts](../frontend/src/lib/domain/parity.test.ts).

### S21 · Representation · Non-AUD default currency, datetime kind-change UTC, CRLF text, float/currency/whitespace and CSV/OPML parity

Six server operations (`field_def.override`, `node.change_type`, `type.move`, `field_def.promote`, `node_snapshot.restore` and CSV `node.import_text`) hardcoded `AUD` instead of respecting the op's or mount's `default_currency`, and converting an existing `date`/`string` field to `datetime` without re-specifying its bounds/default did not emit UTC-canonicalized options across time zones. In addition, `Kind.TEXT` did not normalize `\r\n`, Python CSV import lacked `resolve_node_ref` fallback for `node_link` columns, browser `resolveOrCreateType`/`resolveTypeId` used Unicode `casefold` instead of SQLite ASCII `COLLATE NOCASE`, and browser `fields.ts` diverged from Python on `repr(float)`, `Decimal` currency formatting (`-0`, `1E-7`) and `PY_WS` stripping.

All six operations now accept and propagate `default_currency` from client to server, kind changes to `datetime` emit UTC-canonicalized options, both engines normalize `\r\n` in `Kind.TEXT`, CSV import supports `resolve_node_ref` on both sides, browser type resolution uses `sqliteNocase`, and `fields.ts` matches Python `repr(float)`, `Decimal` and `PY_WS` semantics.

Regression coverage includes `test_default_currency_propagates_across_sync_ops_and_csv_node_link_name` in [test_sync.py](../tests/test_sync.py), `test_replica_promote_field_keeps_original_type_and_datetime_kind_change_sends_utc` in [test_remote_sync.py](../tests/test_remote_sync.py), and “S20/S21: matches Python on Turkish dotted I tags…” in [parity.test.ts](../frontend/src/lib/domain/parity.test.ts).

## 2026-12-16 · v0.1.50

### S07 · Identity and representation · Field defaults kept temporary IDs

Create a node offline and refer to it in a node-link default or a text default such as `[[#-1|target]]`. Values were remapped but defaults could still contain the negative ID, so even nodes created later inherited broken links. The browser, replica and server now remap defaults by field kind, including overrides, pending operations and replay. Plain string defaults stay literal.

A follow-up test caught a hazard in the initial fix. Changing a string field to a node link can turn the literal `-1` into a reference without changing a byte of the default. Looking up only the latest kind during sync could corrupt the undo entry or abort remapping on older text. The TUI keeps the kind and default together in undo history. The server resolves the link even when only the kind was sent.

Regression coverage includes `test_replica_remaps_field_defaults_and_replay` and `test_replica_remap_keeps_original_kind_of_historical_defaults` in [test_remote_sync.py](../tests/test_remote_sync.py) and “remaps temp IDs across tables” in [sync.test.ts](../frontend/src/lib/sync.test.ts).

### S08 · Identity · Offline node links followed a reused name

A browser selected node 2 by name. Before reconnect, another writer renamed node 2 and gave its former name to node 3. Replaying the raw name linked to node 3. The browser now queues the resolved ID when setting a value, adding a field with a value or adding fields in bulk.

Regression coverage is in `test_cached_fields_keep_the_original_target_and_instant` in [test_headless_probe.py](../tests/test_headless_probe.py). It reloads the cache before reconnecting to a real server.

### S09 · Identity · Bulk delete removed replacement fields

A browser or TUI replica deleted a custom field across a selection. Another writer replaced one field under the same name and added one to a previously skipped node. The server repeated the name search across the whole selection. Clients now send the affected owners and matching field IDs. The server checks each owner, name, ID and last-write timestamp. Older queued requests lack field IDs and can only be checked by owner, name and timestamp.

### S10 · Identity · Bulk add redirected follow-up edits

A replica skipped an owner where the field already existed. Before reconnect, another writer removed that field and created a different field with the same name on another selected node. Replaying the entire selection could recreate the removed field and bind a temporary ID to the other writer's field. Clients now queue only the owners actually changed. The server maps IDs only for fields it inserted. An edit targeting an unmapped field fails instead of modifying the other writer's data.

For older bulk additions, the server uses the per-owner temporary IDs to recover which nodes the client changed. S09 and S10 share `test_offline_bulk_fields_do_not_retarget_concurrent_fields` in [test_remote_sync.py](../tests/test_remote_sync.py) and `test_bulk_field_replay_from_older_cache` in [test_sync.py](../tests/test_sync.py).

The browser test “caches only affected owners and exact field IDs for bulk edits” in [sync.test.ts](../frontend/src/lib/sync.test.ts) checks the actual IndexedDB queue.

### S11 · Representation · Datetime values changed on replay

A local time entered in one time zone could be interpreted in the server's zone. JavaScript also discarded digits after milliseconds and wrote three fractional digits where Python wrote six. The browser keeps the microsecond remainder through parsing, comparison and serialization. Clients send UTC instants for datetime values, defaults and bounds, including bulk edits.

Regression coverage includes the Kathmandu browser in S08, `test_replica_datetime_fields_send_utc` and the Python storage comparisons in [parity.test.ts](../frontend/src/lib/domain/parity.test.ts).

### S12 · Representation · Browser accepted duplicate field names

The browser treated `Straße` and `STRASSE` as distinct when adding, renaming or grouping fields. Python case folding considers them equal. Using the shared case-folding helper keeps local validation, inheritance checks and bulk skips consistent with the server.

Regression coverage is “uses Python casefold for field collisions and bulk skips” in [parity.test.ts](../frontend/src/lib/domain/parity.test.ts).

## Earlier releases

| ID | Release and commit | Trigger, cause and fix | Regression test |
| --- | --- | --- | --- |
| S01 | 0.1.45 · `fcdf412` | A mount was replaced while a replica had edits queued. Bind edits to the database UUID so they cannot land on the replacement. | `test_replaced_mount_rejects_replica_edits_until_original_returns` |
| S02 | 0.1.46 · `26954d5` | A crash between a mutation and its receipt allowed a retry to repeat the edit. Commit both atomically. | `test_sync_receipt_and_edit_commit_together` |
| S03 | 0.1.46 · `26954d5` | A damaged or incomplete delta could advance the cursor past missing changes. Validate the response and sequence before applying it. | `test_bad_pull_cannot_advance_cursor_or_replace_replica` |
| S04 | 0.1.47 · `44649a1` | Two offline tabs could choose the same queue position. Allocate positions atomically and match acknowledgements by operation ID. | `test_two_cached_tabs_create_offline_then_reload_and_push` |
| S05 | 0.1.48 · `a0b8ca3` | Bulk field creation missed links to offline nodes. Remap node links and text wikilinks within the initial value. S07 covers the related default path. | `test_offline_bulk_add_node_link_and_text_wikilink_to_temp_node` |
| S06 | 0.1.49 · `285ecc7` | A replica already held a name that a delta briefly assigned to another row. Free affected unique names and apply final row images. | `test_replica_delta_after_reusing_intermediate_name` |

The earlier tests are in [test_remote_sync.py](../tests/test_remote_sync.py), [test_sync.py](../tests/test_sync.py) and [test_pwa_e2e.py](../tests/test_pwa_e2e.py).
