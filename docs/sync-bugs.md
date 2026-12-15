# Sync bug log

Record each reproducible failure with a stable ID, date or release, affected clients, trigger, cause, fix and regression test. Reuse the pattern names below to make repeated causes easy to find. Mark a fix as released only after deployment. The initial history is a selection from commits and regression tests.

## Patterns to watch

| Pattern | Examples | Next test to try |
| --- | --- | --- |
| Identity | S01, S05, S07, S08, S09, S10 | Rename, delete and recreate the target while a client is offline. Check the final target ID as well as agreement between replicas. |
| Ordering | S02, S03, S04, S06 | Pause at a read, write or response. Let a second writer finish, then resume the first. |
| Representation | S07, S11, S12 | Compare the local row, queued payload and server row using different time zones, Unicode and nested references. |

A client and server can agree on the wrong result. For example, both can finish with a link to the replacement node in S08. Assert what the user selected before disconnecting.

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
