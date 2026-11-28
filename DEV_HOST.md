# DEV_HOST.md — Remote build/test host

The local laptop (`nucbox3`, 4 cores) is underpowered. **All CPU-heavy dev work
runs on the remote dev host below**, not locally. This covers:

- `uv sync`, `uv run pytest` (incl. sync fuzz + Playwright/Chrome E2E tests)
- `cd frontend && npm ci / npm test / npm run check / npm run build`
- `uv run python tools/build_css.py`
- Any other build, lint, type-check, or benchmark

Lightweight work (reading/editing files, `git`, small one-off scripts) stays local.

## Host

| Key          | Value                                   |
|--------------|-----------------------------------------|
| SSH target   | `TODO_USER@TODO_HOST`                   |
| Repo path    | `~/other_git/treenode_tui`              |
| Toolchain    | Python 3.14 via `uv`, Node v24 + npm v12, Chrome for Playwright |

## Workflow

The local checkout is the source of truth. Push the working tree to the host,
run the command there, and pull back only generated build artifacts.

```bash
DEV_HOST=TODO_USER@TODO_HOST
DEV_PATH=other_git/treenode_tui

# 1. Sync working tree to the host (never sync venvs, node_modules, or local DBs)
rsync -az --delete \
  --exclude .venv --exclude node_modules --exclude __pycache__ \
  --exclude .pytest_cache --exclude '*.db' --exclude '*.db-*' \
  ./ "$DEV_HOST:$DEV_PATH/"

# 2. Run the CPU-heavy command remotely
ssh "$DEV_HOST" "cd $DEV_PATH && uv run pytest -q"
ssh "$DEV_HOST" "cd $DEV_PATH/frontend && npm test && npm run check && npm run build"
ssh "$DEV_HOST" "cd $DEV_PATH && uv run python tools/build_css.py"

# 3. Pull back build outputs that are committed to the repo
rsync -az "$DEV_HOST:$DEV_PATH/src/treenode/web/static/app/" src/treenode/web/static/app/
rsync -az "$DEV_HOST:$DEV_PATH/src/treenode/web/static/app.css" src/treenode/web/static/app.css
```

## Rules

- Do not commit from the remote host; commit locally after pulling artifacts back.
- If the host is unreachable, say so and ask before falling back to running
  heavy work locally.
