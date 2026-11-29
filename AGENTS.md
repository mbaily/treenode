# AGENTS.md — treenode Project Invariants

This file is automatically loaded by Antigravity sessions and subagents working in this repository. Keep it accurate and concise.

---

## Repository Architecture & Permanent Invariants

- **Storage & Core (`src/treenode/db/`, `src/treenode/core/`):**
  - SQLite is the single source of truth per database file (`schema.py`, `SCHEMA_VERSION = 7` with `sync_change`, `sync_lww`, `sync_client_op`, `sync_id_map`; v7 adds `saved_search.pinned` — pinned searches are web shortcut chips, synced to all devices).
  - `core` never imports `ui` or `web`.
  - Every data mutation MUST go through `Store.action()` / `core/ops.py` (or `versioning.py` / `sheet.py` helpers using `Store.action()`) so it is atomic, recorded in the per-session undo log (`undo_group` / `undo_op`), and tracked in `sync_change` / `sync_lww`.
  - **Simultaneous editing:** Multiple TUI processes and browser sessions can edit the same `.db` concurrently. Web sync endpoints (`core/sync.py`) apply mutations through `core` ops (calling `store.sync()`, respecting `PRAGMA data_version`, field-level LWW timestamps normalized to 6-digit UTC microseconds, and per-session undo) so TUI sessions and other browsers see edits live within ~1–2 seconds.
  - **Subtree notes document** (`core/subtreedoc.py` ⇄ `frontend/src/lib/domain/subtreedoc.ts`, keep in step; parity in `subtreedoc.test.ts`): `@@@ [id] name` sections, round-trips exactly; saving plans changes against the document as opened and applies edits + new nodes (no deletes/moves) as one undo step — sync op `node.edit_subtree` (per-field LWW). TUI `g n`, web `node/ID/notes`.
  - Never break `--readonly` databases or existing schema migrations (`ensure_schema`). Any new SQLite schema changes must increment `SCHEMA_VERSION` with an idempotent `BEGIN IMMEDIATE` migration.
- **Web PWA & Sync Frontend (`frontend/`, `src/treenode/web/`):**
  - Unified local-first **Svelte 5 + TypeScript + Vite + IndexedDB** PWA (`frontend/src/`) compiled into `src/treenode/web/static/app/app.js` and served via `src/treenode/web/templates/spa.html` (legacy htmx routes, templates, and `htmx.min.js` have been retired).
  - Supports both **synced server databases** (opt-in offline IndexedDB cache per mount on `/`, online-only otherwise through the same Svelte 5 UI, with optional LWW Sync Conflict Log) and **standalone browser-only IndexedDB databases** (`/local/<id>/`, create/delete/export/import across JSON, OPML, Markdown, CSV, and indented text).
  - **WebKit / iOS Safari IndexedDB safety:** Never `await` non-IDB promises inside an IndexedDB transaction (Safari auto-commits transactions early). Never pass Svelte 5 `$state` proxies directly to `IDBObjectStore.put()` (unwrap to plain objects first). Keep `navigator.storage?.persist?.()`, PWA update prompt (`SKIP_WAITING` on user Reload), and `BroadcastChannel` multi-tab coordination intact.
  - **IndexedDB layout (v4):** stores `meta`, `prefs` and `rows`. `rows` holds one record per table row, keyed `[dbKey, table, ...primary key]` (node rows stored without notes), plus internal entries `[dbKey, '_notes', node_id]` (notes text), `[dbKey, '_state']` (seq/nextTempId/lastSyncedAt, overlaid on the `meta` record), `[dbKey, '_lww', entity_key]`, `[dbKey, '_outbox', seq]` (seq = queue order) and `[dbKey, '_idmap', kind, client_id]`. Synced edits: the client applies an op with `monotonicUtcNow()` fixed to the op's ts (`withFixedNow`) and the server stamps rows with the same ts (`store.row_stamp`), so the server's echo matches the local rows. `SyncEngine.persist()` diffs against the last save (`planDbWrite`) and writes only changed records — goal is minimal writes to phone flash. Any IDB layout change needs an `IDB_VERSION` bump with an in-place migration in `openIdb()` (see `migrateOldStores`).
  - Multi-database ASGI server (`server.py`): `/` lists mounted DBs + local DBs, `/<name>/...` serves each DB, `/local/...` serves standalone browser DBs, `/manifest.webmanifest` and `/sw.js` are dynamically prefix-scoped (`pwa.py`), `/admin/*` is loopback-only token-authenticated for `treenode-ctl`, `/static/*` serves bundled assets.
  - Deployed behind Caddy at a configurable subpath via `X-Forwarded-Prefix` (e.g. `/treenode_web/`) with HTTP `basic_auth` (`crossorigin="use-credentials"` on manifest, `credentials: "same-origin"` in SW precache). **Never hardcode root `/` URLs** — every URL, `<base href>`, manifest `start_url`/`scope`, and Service Worker scope must respect the public prefix.
- **Deployment (`deploy/`, `deploy.sh`):**
  - Production runs via systemd (`/opt/treenode_tui`, `treenode-web.service`) with Python only (`deploy.sh` uses `uv sync --no-dev --frozen`).
  - **Production must not require Node/npm at runtime** — prebuild frontend assets into `src/treenode/web/static/app/` and CSS into `src/treenode/web/static/app.css` (`uv run python tools/build_css.py`) and keep `frontend/`, `node_modules/`, `tools/`, and `src/treenode/web/static/tailwind.js` excluded in `deploy.sh`.
- **Styling:**
  - Pure black DaisyUI (`#000`, `data-theme="black"`) + vendored `daisyui.min.css` + prebuilt Tailwind utilities in `src/treenode/web/static/app.css`.
  - Whenever Tailwind classes change in `frontend/src/` or templates, run `uv run python tools/build_css.py` so `app.css` stays complete with no runtime Tailwind compiler.
- **Remote dev host:** Run all CPU-heavy work (builds, `pytest`, `npm test/check/build`, `build_css.py`) on the remote host described in [`DEV_HOST.md`](DEV_HOST.md), not locally.
- **Headless debugging API (`frontend/src/lib/`):** `client.ts` (`TreenodeClient`: `mutate()`, undo/redo, and one typed command per edit, each bundling the domain op with its exact sync message — **components must call `ctrl.run(() => ctrl.client.<command>(…), toast)`, never build sync payloads themselves**; use `{ onApplied }` for UI updates at local-apply time; `DbController` delegates to it), `storage_probe.ts` (`StorageProbe`: every IndexedDB put/delete/commit with sizes, per table), `headless.ts` (`openHeadless`: the client on `fake-indexeddb` against a real treenode-web via Node fetch; not in the browser bundle). Run any code/scenario: `cd frontend && npm run headless -- --url http://127.0.0.1:3109 --mount NAME --eval "await client.renameNode(find('X'), 'Y')"` (or a scenario file, see `scripts/scenarios/`); `npm run probe:checkbox` is a ready-made example. `tests/test_headless_probe.py` checks write patterns and that every command round-trips to the server (client tables == server tables). `scripts/scenarios/fuzz.ts` (pytest: `tests/test_headless_fuzz.py`) is a seeded random walk of commands, other-device edits, reloads (`h.reopen()`), offline periods and faults (`h.net` NetworkSim, `idbFaults`), checking `verifyStorage()` (IndexedDB == memory) and client == server; rerun a failing `--seed N` to reproduce. In a browser, `treenode-web --debug-api` exposes the same client + probe as `window.treenode` (`frontend/src/lib/debug.ts`; `treenode.help()`), e.g. on a phone via Safari Web Inspector. Prefer this over Playwright for storage/sync investigations; keep a few real-browser tests for WebKit quirks.
- **Toolchain & Testing:**
  - Python 3.14 via `uv` (`uv run pytest`).
  - Node v24 + npm v12 locally (`cd frontend && npm test && npm run check && npm run build`).
  - Cross-engine Python-vs-JS parity tests (`parity.test.ts`, `sheet.test.ts`, `versioning.test.ts`, `io_formats.test.ts`), frontend unit tests (`query_complete.test.ts`, `pwa.test.ts`, `sync.test.ts`), randomized multi-client sync fuzz tests (`tests/test_sync_fuzz.py`), and real Chrome/Playwright E2E tests (`tests/test_web_browser.py`, `tests/test_web_spreadsheet.py`, `tests/test_versioning.py`, `tests/test_pwa_e2e.py`).

---

## Known Gaps & Backlog

- **Intentionally TUI-Native:**
  - Full Vim modal navigation (`j/k/h/l`, `V` visual range, jump list, custom `config.json` keybindings) and `$EDITOR` / `Ctrl+G` editing.
