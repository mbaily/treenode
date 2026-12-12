# TUI handoff · 13 December 2026

All recommended changes from the [audit](missing_from_tui.md) are committed locally on `master`. Nothing has been pushed or deployed. Update both the desktop and Python server for the sync fixes. See the [user guide](USER_GUIDE.md#149-batch-planner) for shortcuts.

- `2bd2156` adds Planner (`g r`), favourites (`g f`), pinned searches (`g F`) and fixes offline paste, conflict handling, ID remapping, live results and queued full sync.
- `f1a323b` fixes invalid UTF-8 handling on piped CLI imports.
- `322a46a` protects pending edits on read-only servers, warns older desktops about Planner compatibility, and adds server history (`R` in `:log`), spoken previews (Enter in `:voices`) and Tab query completion.

## Verification results

### Earlier run (pre-`f1a323b` / `322a46a`, without Caddy on `PATH`)

- Log: `/tmp/treenode-suite-2bd2156.log`. The background process exited past 96% before printing a pytest summary.
- Observed symbols in the log: 1 failure at 36% (the pre-`f1a323b` piped UTF-8 stdin failure) and 4 skips total — 1 in `tests/test_pwa_e2e.py` (missing `caddy`), 2 in `tests/test_web_admin.py` (`behind_caddy` fixture: `test_behind_caddy_subpaths` and `test_browser_behind_caddy`, missing `caddy`), and 1 near the end in `tests/test_web_json_export_e2e.py:367` (missing Playwright WebKit).
- Focused runs reported prior to handoff: 108 focused Python tests, 132 frontend tests, and 200 expanded replica fuzz seeds passed.

### Final verification on `a0af6fd` (local laptop; `192.168.1.245` unreachable)

- **Full Python suite** (`PATH="/tmp/treenode-caddy.axzbAk7t:$HOME/.nvm/versions/node/v24.14.1/bin:$PATH" uv run --frozen pytest -ra`, log `/tmp/treenode-suite-head.log`): **1203 passed, 1 skipped, 0 failed** (1 `StarletteDeprecationWarning` in `tests/test_event_log.py:5`) in 736.23s (12m16s).
  - All three Caddy reverse-proxy tests (`tests/test_pwa_e2e.py` and both `behind_caddy` tests in `tests/test_web_admin.py`) ran and passed.
  - Only skip: `tests/test_web_json_export_e2e.py:367` — Playwright WebKit executable not installed locally (`~/.cache/ms-playwright/webkit-2388/pw_run.sh`).
- **Frontend suite** (`cd frontend && npm test && npm run check`): **132 passed across 23 test files** (including cross-engine Python-vs-JS parity tests); `svelte-check` reported **0 errors and 0 warnings**.
- **Unresolved issues:** None in the committed TUI and sync changes. Nothing has been pushed or deployed.

## Original handoff notes

The earlier run command on this laptop while the temporary Caddy directory exists:

```sh
PATH="/tmp/treenode-caddy.axzbAk7t:$HOME/.nvm/versions/node/v24.14.1/bin:$PATH" uv run --frozen pytest -ra
```

Leave `docs/web-ui-labels_2026-12-13.md` alone.
