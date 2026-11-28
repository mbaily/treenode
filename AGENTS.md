# AGENTS.md — treenode Project Invariants

This file is automatically loaded by Antigravity sessions and subagents working in this repository. Keep it accurate and concise.

---

## Repository Architecture & Permanent Invariants

- **Storage & Core (`src/treenode/db/`, `src/treenode/core/`):**
  - SQLite is the single source of truth per database file (`schema.py`, `SCHEMA_VERSION = 6` with `sync_change`, `sync_lww`, `sync_client_op`, `sync_id_map`).
  - `core` never imports `ui` or `web`.
  - Every data mutation MUST go through `Store.action()` / `core/ops.py` (or `versioning.py` / `sheet.py` helpers using `Store.action()`) so it is atomic, recorded in the per-session undo log (`undo_group` / `undo_op`), and tracked in `sync_change` / `sync_lww`.
  - **Simultaneous editing:** Multiple TUI processes and browser sessions can edit the same `.db` concurrently. Web sync endpoints (`core/sync.py`) apply mutations through `core` ops (calling `store.sync()`, respecting `PRAGMA data_version`, field-level LWW timestamps normalized to 6-digit UTC microseconds, and per-session undo) so TUI sessions and other browsers see edits live within ~1–2 seconds.
  - Never break `--readonly` databases or existing schema migrations (`ensure_schema`). Any new SQLite schema changes must increment `SCHEMA_VERSION` with an idempotent `BEGIN IMMEDIATE` migration.
- **Web PWA & Sync Frontend (`frontend/`, `src/treenode/web/`):**
  - Unified local-first **Svelte 5 + TypeScript + Vite + IndexedDB** PWA (`frontend/src/`) compiled into `src/treenode/web/static/app/app.js` and served via `src/treenode/web/templates/spa.html`.
  - Supports both **synced server databases** (opt-in offline IndexedDB cache per mount on `/`, online-only otherwise through the same Svelte 5 UI) and **standalone browser-only IndexedDB databases** (`/local/<id>/`, create/delete/export/import JSON).
  - **WebKit / iOS Safari IndexedDB safety:** Never `await` non-IDB promises inside an IndexedDB transaction (Safari auto-commits transactions early). Keep `navigator.storage?.persist?.()` and `BroadcastChannel` multi-tab coordination intact.
  - Multi-database ASGI server (`server.py`): `/` lists mounted DBs + local DBs, `/<name>/...` serves each DB, `/local/...` serves standalone browser DBs, `/manifest.webmanifest` and `/sw.js` are dynamically prefix-scoped (`pwa.py`), `/admin/*` is loopback-only token-authenticated for `treenode-ctl`, `/static/*` serves bundled assets.
  - Deployed behind Caddy at a configurable subpath via `X-Forwarded-Prefix` (e.g. `/treenode_web/`) with HTTP `basic_auth` (`crossorigin="use-credentials"` on manifest, `credentials: "same-origin"` in SW precache). **Never hardcode root `/` URLs** — every URL, `<base href>`, manifest `start_url`/`scope`, and Service Worker scope must respect the public prefix.
- **Deployment (`deploy/`, `deploy.sh`):**
  - Production runs via systemd (`/opt/treenode_tui`, `treenode-web.service`) with Python only (`deploy.sh` uses `uv sync --no-dev --frozen`).
  - **Production must not require Node/npm at runtime** — prebuild frontend assets into `src/treenode/web/static/app/` and CSS into `src/treenode/web/static/app.css` (`uv run python tools/build_css.py`) and keep `frontend/`, `node_modules/`, `tools/`, and `src/treenode/web/static/tailwind.js` excluded in `deploy.sh`.
- **Styling:**
  - Pure black DaisyUI (`#000`, `data-theme="black"`) + vendored `daisyui.min.css` + prebuilt Tailwind utilities in `src/treenode/web/static/app.css`.
  - Whenever Tailwind classes change in `frontend/src/` or templates, run `uv run python tools/build_css.py` so `app.css` stays complete with no runtime Tailwind compiler.
- **Toolchain & Testing:**
  - Python 3.14 via `uv` (`uv run pytest`).
  - Node v24 + npm v12 locally (`cd frontend && npm test && npm run check && npm run build`).
  - Cross-engine Python-vs-JS parity tests (`parity.test.ts`, `sheet.test.ts`, `versioning.test.ts`), randomized multi-client sync fuzz tests (`tests/test_sync_fuzz.py`), and real Chrome/Playwright E2E tests (`tests/test_web_browser.py`, `tests/test_web_spreadsheet.py`, `tests/test_versioning.py`, `tests/test_pwa_e2e.py`).

---

## Known Gaps & Backlog

- **Query & Search Ergonomics:**
  - Strip leading `?` automatically in Tags filter, Tree filter, and Select-by-query (Saved Searches already strips it) so queries copy/paste seamlessly from the navbar search box.
  - Multi-line `<textarea>` editor for long v2 queries in Saved Searches (`BookmarksView.svelte`) and filter bars.
  - Live autocomplete for `#tags`, `type:`, `under:`, and field names in v2 query inputs.
  - Saved search reordering (`↑`/`↓` in Web & TUI using existing `saved_search.position`).
- **Web UI Daily-Use & Polish:**
  - Inline node rename directly on tree rows (`TreeView.svelte`) without opening Node Details.
  - Drag-and-drop node reordering/reparenting in `TreeView.svelte`.
  - Resolve `#quick-add` bar overlapping the top tree toolbar (`Paste`, `Fields`, `Wrap`, `Expand/Collapse all`) when 1 node is selected without causing vertical layout shift on tree rows.
  - Web keyboard-shortcuts reference modal (`?`) documenting `/`, `⌘K`, `'<letter>`, spreadsheet, and Markdown reader keys.
  - PWA update prompt ("New version available — Reload") when a new Service Worker installs (`frontend/src/lib/pwa.ts`).
- **Offline, TUI Parity & Maintenance:**
  - TUI live hierarchical Tree Filter mode (matching Web's `?filter=...` tree view rather than flat `SearchResultsScreen` only).
  - Client-side OPML, Markdown, and CSV import/export in `ToolsView.svelte` for offline/local-only DBs (currently JSON + indented text offline; all 5 formats online).
  - Optional conflict notification/log when an offline LWW edit loses a timestamp race on reconnect.
  - Legacy htmx cleanup: `src/treenode/web/app.py`, ~20 Jinja fragment templates, and `htmx.min.js` are still maintained alongside the Svelte 5 SPA (primarily exercised by `tests/test_web.py`).
- **Intentionally TUI-Native:**
  - Full Vim modal navigation (`j/k/h/l`, `V` visual range, jump list, custom `config.json` keybindings) and `$EDITOR` / `Ctrl+G` editing.
