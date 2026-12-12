# TUI handoff · 13 December 2026

All recommended changes from the [audit](missing_from_tui.md) are committed locally on `master`. Nothing has been pushed or deployed. Update both the desktop and Python server for the sync fixes. See the [user guide](USER_GUIDE.md#149-batch-planner) for shortcuts.

- `2bd2156` adds Planner (`g r`), favourites (`g f`), pinned searches (`g F`) and fixes offline paste, conflict handling, ID remapping, live results and queued full sync.
- `f1a323b` fixes invalid UTF-8 handling on piped CLI imports.
- `322a46a` protects pending edits on read-only servers, warns older desktops about Planner compatibility, and adds server history (`R` in `:log`), spoken previews (Enter in `:voices`) and Tab query completion.

## Resume here

Check `tail -40 /tmp/treenode-suite-2bd2156.log` on the laptop. The full Python run was past 84% at handoff. It began before the final changes. Its known stdin failure passed after the fix, and the skipped proxy test passed separately with a temporary Caddy binary. Check the final summary for any other failures.

The focused Python run passed 108 tests. All 132 frontend tests and 200 expanded replica fuzz seeds passed. Later Planner, read-only race, history paging and queued sync checks also passed.

The user authorized local testing for this session because the laptop is off the dev host network. To repeat the suite here while the temporary Caddy directory exists, run from the repo root:

```sh
PATH="/tmp/treenode-caddy.axzbAk7t:$HOME/.nvm/versions/node/v24.14.1/bin:$PATH" uv run --frozen pytest -ra
```

Leave the pre-existing untracked `docs/web-ui-labels.md` alone.
