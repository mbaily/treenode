# Designing and testing reliable sync in treenode

No single language or technique would have caught all 47 failures in the [sync bug log](sync-bugs.md) through v0.1.61. Functional programming would have made some mistakes harder to express and others easier to reproduce. The biggest opportunity is to specify what each edit means when another device changes the database before the edit arrives.

**Keep Python and TypeScript for now. Start with an independent model of user intent and test it against the existing clients.** Use the recurring failures below to decide which parts of the protocol to model formally and which parts of the implementation to share.

## What the first 47 bugs tell us

| Pattern | Bugs | Most useful defence |
| --- | ---: | --- |
| Ordering | 21 | Explicit state transitions, atomic persistence and deterministic scheduling |
| Identity | 16 | Permanent IDs, typed references and explicit destinations |
| Representation | 9 | Shared domain logic, canonical encodings and cross-language tests |
| Poison op | 2 | Validate each operation at the protocol boundary and isolate failures |

S07 appears under both identity and representation. **37 distinct bugs involved identity or ordering.** Even if every client ran the same code, that code could still select the wrong target or apply an edit twice.

## Test what the user intended

S25 shows why convergence alone is insufficient. A browser sees siblings A and B. The user indents B under A while offline. Another writer inserts X between them before the browser reconnects.

| Initial tree | Offline result | Server before replay | Incorrect replay | Intended replay |
| --- | --- | --- | --- | --- |
| A<br>B | A<br>↳ B | A<br>X<br>B | A<br>X<br>↳ B | A<br>↳ B<br>X |

The old server found B's previous sibling at replay time and chose X. Every client could then agree on the wrong tree. A test comparing their final tables would pass.

An independent reference model should record A's identity when the user acts. In this example, A is still a valid parent and no one else moved B, so the test should require B's parent to be A. In a separate test, delete A before replay and require the documented conflict outcome. Computing the expected parent with the production indent function would repeat the same mistake.

For each generated edit, record the selected entities, the values the user observed, any destination or sibling anchor, and the permitted outcomes under conflict. For destructive operations, include the affected dependents. For example, S30 should generate a child added after an offline folder deletion and check that the stale deletion spares the new child.

Use a property-based state machine, such as Hypothesis in Python, to generate histories and shrink failures to short reproductions. Keep the existing checks for database integrity, convergence and agreement between memory and IndexedDB.

## Model the sync protocol with TLA+

Start with a small model of two tabs sharing IndexedDB, a TUI replica and a server. Represent each client's volatile state separately from its durable queue, saved rows and sync cursor. Allow the network to delay, duplicate or drop messages. Let any client restart between steps.

| Property to check | Related bugs |
| --- | --- |
| A server edit and its receipt commit together. Retrying the same operation ID has at most one effect. | S02, S44 |
| A cursor advances only through changes the replica has applied. | S03, S19 |
| A save, pull or reload cannot silently discard another pending edit. | S04, S18, S39 |
| Undo cannot discard an operation that may already have committed without accounting for its outcome. | S17, S35, S44 |
| Once offline cancellation succeeds, a restart cannot requeue the cancelled edit. | S47 |
| Replaying an edit cannot silently redirect it to a replacement entity. | S08, S24, S33 |

One useful first exercise is to model S47 with a single queued edit. Separate clearing the in-memory queue, committing the IndexedDB transaction and reporting success. Allow a crash between any two steps. The model should expose the failure if the browser reports success before the cancellation is durable.

A model checker can explore the event orderings within the chosen bounds and return a counterexample when a property fails. Its conclusions depend on the model and the properties supplied. Replay counterexamples against the implementation, including real storage and browser behaviour.

## Make failures reproducible

Build on the [headless browser client and network simulator](../frontend/src/lib/headless.ts), [IndexedDB fault injection](../frontend/src/lib/idb.ts), [randomised browser scenarios](../frontend/scripts/scenarios/fuzz.ts) and [TUI transport and restart tests](../tests/test_remote_sync.py).

Give the test harness control over clock skew, request delivery, response decoding, transaction completion, tab suspension and process restarts. Pause at these boundaries so a second writer can finish before the first resumes. Save the seed, initial database, commands and event schedule with each failure. A random seed alone cannot reproduce timing controlled by the operating system.

Run the same short histories through the online browser, cached browser and TUI replica wherever their guarantees overlap. Check offline durability only for clients that promise it. Keep real browser tests for service workers, multi-tab coordination and WebKit transaction behaviour.

## What a functional design would change

For a new implementation, a good fit would be a shared Rust core exposed to Python through PyO3 and compiled to WebAssembly for the browser. Python could still host the TUI and server, Svelte could still render the browser UI, and SQLite and IndexedDB could remain the storage engines.

The key design choice is a pure transition function. Given the current state and an event, it returns the next state and a list of requested effects.

```rust
fn transition(
    state: SyncState,
    event: SyncEvent,
) -> Result<(SyncState, Vec<Effect>), SyncError>
```

Adapters perform database writes and network requests, then feed outcomes back as events. For example, requesting a save and receiving confirmation that the transaction committed are separate events. Tests can insert a restart between them.

Use distinct types for node, field, type and operation IDs. Represent queued, in-flight, awaiting-confirmation, confirmed, rejected and cancelled operations as explicit variants. Require each transition to handle the relevant variants. Validate incoming data before constructing these types, since cached clients may send older or malformed messages.

Haskell, OCaml and F# also support this style. The same separation of decisions from effects can be introduced incrementally in Python and TypeScript. A shared implementation would be particularly valuable for Unicode case folding, date and currency conversions, field validation, sorting, tag parsing and import formats.

## Give entities permanent identities

For a new protocol, generate a permanent UUID on the originating device and carry it unchanged through the browser, server and TUI. SQLite can retain integer keys internally. A stable external identity would remove much of the temporary-ID rewriting in links, defaults, snapshots and undo records seen in S05, S07 and S15.

Keep the entity ID separate from the operation ID used for retries. Define what happens when two devices independently create the same unique name. In particular, merging a creation into an existing row must not silently grant subsequent edits permission to rename or delete that row (S24 and S33).

For the current application, assess migration costs before changing identity schemes. Existing databases, queued edits from older clients, exported documents and saved history all need a compatible interpretation.

## Are a shared Rust core and permanent UUIDs enough?

They are a good foundation. A shared Rust core gives the server, TUI and browser one implementation of the rules. Permanent UUIDs let all three refer to the same entity from the moment it is created offline. **The third piece is a versioned sync protocol that specifies what an edit means when the world has changed since the user made it.**

Consider moving B under A, immediately before C. UUIDs identify all three nodes. If another writer moves C out of A before replay, the server still has to decide where B belongs. Every client could execute identical Rust code and silently put B somewhere the user never intended.

### Decisions the protocol needs to make

| Question | Suggested rule for treenode |
| --- | --- |
| What did the user choose? | Record the destination parent and following sibling at edit time. Distinguish an explicit move to the end from a missing anchor. Capture resolved defaults such as a new child's type. |
| What if the underlying data changed? | Specify a conflict policy for each command. For the move above, a conservative policy would report a conflict if C has left A. Check for cycles and concurrent moves of B as well. For deletes, check newly added dependents. |
| Which edit wins? | Record the database UUID and the revision the client observed. Use the server's change sequence to order committed changes. Define which independent field edits can merge and which changes invalidate an operation. A sequence number alone cannot decide that. |
| What survives a crash or a lost reply? | Persist the local edit and its queued operation atomically. Commit the server mutation and its receipt together. Retry with the same operation ID. If undo arrives while the outcome is unknown, resolve the original operation before deciding whether a compensating edit is needed. |
| How do old clients reconnect? | Version queued operations as well as network requests. Preserve the meaning of old payloads during upgrades. If an operation cannot be interpreted safely, retain it for recovery and explain the conflict. |

### A first experiment for the existing application

Try one complete operation, such as a sibling move, on disposable replicas. Give existing test nodes UUIDs once on the server and distribute that mapping to each replica. Let offline clients allocate UUIDs for new nodes. Keep SQLite's local integer keys and the current production protocol during the experiment.

Implement the move rules once in Rust, call them from Python on the server and TUI, and run the same code through WebAssembly in the browser. Leave SQLite transactions, IndexedDB transactions and network requests in their existing adapters. Compare the proposed results with the independent reference model before allowing the new code to write production data.

The experiment should cover an offline-created sibling, an intervening insertion, a deleted or moved anchor, a lost acknowledgement, undo followed by a restart, and an older cached browser reconnecting. Check the intended destination, the durable queue and the number of times the edit took effect. Use the results to decide whether to expand the shared core.

## How the shared Rust core would use storage

Use **thin storage adapters around a functional core**. Rust decides what an edit means and which records must change. Each adapter reads the required data, commits the changes using its database's transaction mechanism and reports the outcome to the core. This is an application of hexagonal architecture, also known as ports and adapters.

```text
Python TUI and server                 Svelte browser
         │                                  │
    PyO3 / native                      WebAssembly
         │                                  │
         └──────── Same Rust source ────────┘
                 Domain and sync rules
                  ↑                 ↓
          State and outcomes    Changesets
                  │                 │
         ┌────────┴─────────────────┴───────┐
    SQLite adapter                  IndexedDB adapter
    TUI and server              Cached and local browsers
```

The two builds run independently. An online-only browser can run the same rules against in-memory state and send commands to the server without maintaining an IndexedDB replica.

### Choose the boundary between Rust and the databases

One option is to give Rust a common storage interface with methods such as `get_node`, `get_children`, `get_fields` and `commit`. That lets domain operations request individual records as they run. It also makes those operations responsible for coordinating reads across SQLite's synchronous calls and IndexedDB's asynchronous requests.

For treenode, prefer **pure operations that return changesets**. The host supplies the relevant state, the command and context such as the operation ID and timestamp. The same inputs should produce the same plan in both builds.

```rust
fn execute(
    state: &State,
    command: Command,
    context: &Context,
) -> Result<ChangeSet, DomainError>
```

The sync state machine can call `execute` and request a commit as one of its effects. Keep the command that travels between devices separate from the changeset calculated for a particular database revision. The server evaluates the command against its own current state before committing any writes.

### Example of an atomic move

For the command “move B under A immediately before C”, the core would produce a plan covering four things.

| Part of the changeset | Example |
| --- | --- |
| Preconditions | B still has its expected parent, C still belongs to A, and the relevant sibling lists and ancestry have not changed since planning. |
| Mutations | Change B's parent, adjust affected sibling positions and update the required metadata. |
| Undo information | Record B's previous parent and position, along with the conditions under which the move can safely be reversed. |
| Sync information | On a replica, queue the original command with its operation UUID, target UUIDs and observed revision. On the server, record the operation's result for retries. |

**Check the preconditions and write the changes in the same transaction.** Another tab could insert a sibling after Rust computed the positions but before the adapter starts writing. Checking B and C alone would miss that insertion. A first implementation could check a database revision that advances on every relevant write. More selective checks could follow if unrelated edits cause too many retries.

If a check fails, abort the transaction and return fresh state to Rust. The core can then recalculate positions around the original anchor or report a conflict if the destination is no longer valid. Report success only after the transaction commits.

### Responsibilities of each layer

| Layer | Responsibilities |
| --- | --- |
| Shared Rust core | Tree and field rules, validation, identity, queries, conversions, imports, exports, conflict policy, undo semantics and changeset planning |
| SQLite adapter | Read rows, resolve local keys and apply domain changes through `Store.action()` so undo and sync tracking stay atomic. Keep server receipts in the same transaction as the corresponding edits. |
| IndexedDB adapter | Read and write plain records, check for concurrent tab changes, preserve unrelated queued edits and commit changed rows with their queue updates. |
| Host and UI | Network transport, authentication, clocks, browser lifecycle, rendering, keyboard and touch interaction |

For IndexedDB, complete any network calls and other asynchronous work outside the write transaction. During the transaction, await only IndexedDB requests. This keeps the transaction short and avoids early commits on WebKit.

### Share the logical model and allow different storage layouts

| Logical data | SQLite | IndexedDB |
| --- | --- | --- |
| Nodes and fields | Relational tables with local integer keys | Individual records keyed by database, table and primary key |
| Notes | Node column | Separate notes records so a small tree edit need not rewrite a large note |
| Pending replica edits | `sync_outbox` | Ordered outbox records |
| Sync progress | Database metadata and change tracking | Cached state, cursor and conflict metadata |

Keep physical indexes and migrations specific to each adapter. Preserve incremental browser writes to limit phone storage activity.

Use a hybrid loading strategy. Keep the tree index, identities, names, type definitions and frequently used sync metadata in memory. Load large notes, field values, snapshots and older history as operations need them. If the core needs more records, it can describe the missing data so the host can fetch it and resume planning before opening the write transaction.

### Add a simulated storage adapter

Run the same Rust operations against an in-memory adapter that can inject stale reads, concurrent writes, transaction aborts, storage exhaustion and crashes. Keep committed state separate from pending writes so a simulated restart discards only uncommitted work. Compare each outcome with the independent reference model. Replay representative failures against real SQLite and IndexedDB to check that the adapters honour the same guarantees.

### Consider SQLite in the browser separately

SQLite compiled to WebAssembly with the browser's Origin Private File System (OPFS) could allow more SQL and schema reuse. It would also require migrating existing browser data and testing bundle size, multi-tab coordination, offline recovery and Safari compatibility. Keep IndexedDB for the first experiment so the team can evaluate the shared Rust rules independently of a storage migration.

## Where CRDTs fit

Conflict-free replicated data types can provide convergence for operations with well-defined merge rules. A tree editor also needs policies for moves that could form cycles, sibling ordering, cascading deletes, unique names, typed fields, snapshots and undo. A convergent result can still violate the user's intent, as S25 illustrates. Evaluate CRDTs for individual features with clear merge semantics before considering a wider redesign.

## Recommended order of work

1. Turn the bug log into explicit correctness properties. Start with target identity, retry safety and durable cancellation.
2. Add an independent reference model to the existing fuzz tests. Begin with indent, move, delete and undo.
3. Model the queue, receipts and restart behaviour in TLA+. Replay failing schedules in the browser and TUI harnesses.
4. Centralise operation validation and conflict checks. Require each operation to identify the rows it can change, including dependent rows affected by a cascade.
5. Run the [shared-core experiment](#a-first-experiment-for-the-existing-application). Measure the reduction in duplicated rules against build, deployment and migration costs before expanding it.
