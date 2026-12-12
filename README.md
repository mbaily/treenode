# treenode

A keyboard-driven terminal editor for arbitrary hierarchical trees of nodes,
built with [Textual](https://textual.textualize.io/). Everything is stored in
one self-contained SQLite file. See [docs/USER_GUIDE.md](docs/USER_GUIDE.md) for the complete TUI user guide and
[docs/SPEC.md](docs/SPEC.md) for the full design.

```
./run.sh                                    # opens ./treenode.db (created if missing)
./run.sh path/to/file.db [--readonly]
uv run treenode path/to/file.db             # same, without the wrapper
./run_web.sh notes.db                       # web UI on http://127.0.0.1:3109/notes/
treenode-ctl add other.db                   # also serve other.db at …/other/
./create_db.py work                         # create & mount a DB in /encrypted/web_apps_data/treenode_tui/
./rename_db.py treenode.db my_lists.db      # rename a database with its -wal/-shm files
uv run pytest                               # ~350 tests, about 5 minutes
```

The terminal app and the web app can have the **same file open at the same
time** — as can several terminals and browsers. Each sees the others' edits
within a second or two, and undo only undoes your own actions (it is refused,
with a message, if someone else has changed the same thing since).

From the tree, use `g r` for the [Batch Planner](docs/USER_GUIDE.md#149-batch-planner),
`g f` for favourite lists, and `g F` for pinned searches. In `:searches`, press
`p` to pin and `v` to choose List or Tree. Upgrade both the desktop client and
the web server for offline edits to newly imported nodes to sync correctly.

## Linux client with a private TLS server

For a fresh checkout on a Linux machine, install Git,
OpenSSH, and [uv](https://docs.astral.sh/uv/getting-started/installation/) first.
Clone the code and copy your server's public root CA to a location outside the checkout.

```bash
git clone https://github.com/mbaily/treenode.git
cd treenode
ca="$HOME/.config/treenode/server-root-ca.crt"
mkdir -p "$(dirname "$ca")"
scp user@your-server:/path/to/root-ca.crt "$ca"
uv run --locked treenode clone --ca-cert "$ca" \
  https://your-server.example.com:9443/treenode_web/
```

Choose a database from the list. Treenode creates a local file such as
`my_lists.db` and opens it. If the destination file already exists, the command
reports its path and exits. The clone prompts for your web login if credentials
are needed and saves the CA path for future syncs. The root CA can verify
renewed Caddy certificates issued by that same CA.

To reopen a replica, pass its SQLite filename.

```bash
uv run --locked treenode my_lists.db
```

Passing a specific database URL to `treenode clone` also works for scripts that
clone a database and exit.

## Windows 11 client with a private TLS server

In PowerShell, install Git and uv if needed. Open a new PowerShell tab afterward.

```powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e
```

If `Get-Command ssh, scp` reports either command missing, install the
[Windows OpenSSH Client](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse)
from an administrator PowerShell window with
`Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0`.

Clone the repository and copy your private root CA over SSH.

```powershell
git clone https://github.com/mbaily/treenode.git
Set-Location treenode

$configDir = Join-Path $HOME '.config\treenode'
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
$ca = Join-Path $configDir 'server-root-ca.crt'
scp user@your-server:/path/to/root-ca.crt "$ca"

uv run --locked --no-dev treenode clone --ca-cert "$ca" https://your-server.example.com:9443/treenode_web/
```

uv installs Python 3.14 if needed. Enter your web login and select a database
to clone and open it. To reopen the replica later, run
`uv run --locked --no-dev treenode my_lists.db` from the checkout.

## Features

- Arbitrary tree with ordered siblings, folding, hoisting, bookmarks, jump list
- Vim-style keys (`j/k/h/l`, `gg/G`, `/ ? n N`, `dd`, `x y p P`, `V`, `u`, `ctrl+r`, `:`)
- Selection: `space`, visual range `V`, subtree `*`, all `ga`, invert `gi`, or by query `:select`
- Bulk move (`x` then `p`/`P`, or `M` with a picker), bulk delete to trash, clone
- Persistent undo/redo (survives restarts; `:undolist`, `:undo clear`)
- Hashtags parsed from name, notes and text fields, plus manual and per-type tags
- Notes edited in `$EDITOR`; `ctrl+g` edits name, tags, notes and text fields together in `$EDITOR`; `g n` edits a whole subtree's names and notes as one document (web: `node/ID/notes`, summary + Edit all)
- Custom fields: string, text, integer, float, currency (per-value code), boolean,
  date, datetime, enum, url, node link — with required/default/min/max/regex/rollups
- Node types in their own tree with field inheritance and per-subtype overrides
- Incremental (substring) search everywhere; separate fuzzy path finder (`ctrl+p`)
- Query language (v2 filter DSL) for live hierarchical tree filtering (`f` / `:filter` / `:unfilter`), saved searches (reorderable with `J`/`K`), `:select`, and query-scoped Tags browser: `(#work OR #home) completed=false due<=+7d parent:(type:Project) sort:due`
- Import/export: JSON (full fidelity), OPML, Markdown, CSV, indented text; clipboard copy/paste
- Trash with restore/purge, tag browser with rename/merge, integrity check & repair,
  automatic backup on start

## Web UI (PWA)

`treenode-web FILE.db` (or `./run_web.sh`) serves a local-first **Svelte 5 + TypeScript + IndexedDB PWA**
with a pure-black DaisyUI theme and prebuilt assets (no Node required in production):

- **Online & opt-in offline sync**: Mounts work online by default through the Svelte 5 SPA (with server-inlined
  Frame-1 bootstrap and live ~1.5s sync), or can be toggled to **offline-cached mode** per database on `/`
  with field-level LWW sync, optional Sync Conflict Log/notifications, PWA update prompt, and multi-tab `BroadcastChannel` coordination.
- **Quick todos** opens a hoisted list in full-screen mode with the add-child field just below its breadcrumb.
  Within a database mount, bookmark `todos?path=Todos%20Nov%202026/Todos%202026-12-06`.
  Star a node on its details page (TUI: `*` on the details screen or `:favourite [on|off]`) to add a Quick Todos chip above the tree on all synced devices.
  Names are case-sensitive. Use a single name or enough consecutive breadcrumb names to identify one visible node.
- **Standalone local browser databases** (`/local/<id>/`): Create, edit, and export/import JSON, OPML, Markdown, CSV, and indented text completely offline in IndexedDB.
- **Full TUI parity**: Tree folding/hoisting, live v2 DSL tree filtering with live query autocomplete & multi-line query editors,
  inline node rename (`F2` or pencil button), drag-and-drop node reordering & reparenting, keyboard shortcuts reference (`?`),
  inline row fields & missing-required `!` indicators, bulk move/indent/outdent/clone/tag/type/field ops, sort children, paste outline,
  full-screen Markdown reader with TOC & links, interactive `[[wikilink]]` disambiguation & broken-link creation,
  spreadsheets with formula engine & column width persistence, branches & node/DB snapshots with diffs,
  query-scoped Tags browser with rename/merge, reorderable saved searches, Trash batch restore, Undo history jump/clear,
  and Tools (JSON/OPML/Markdown/CSV/Text import & export offline & online, integrity check & repair, manual file backup).
- Listens on `127.0.0.1:3109` by default and has no login of its own — publish it only behind an authenticating proxy.

One server serves many databases, each at its own subpath. Manage the
mappings from a terminal at any time:

```
treenode-ctl add ~/notes/work.db work      # serve it at …/work/  (name defaults to the file name)
treenode-ctl add --create ~/notes/new.db   # make a new database, serve it at …/new/
treenode-ctl add --readonly ~/archive.db
treenode-ctl list                          # every subpath -> file, with node counts or errors
treenode-ctl remove work                   # stop serving it (the file is kept)
```

The root page lists all mounted databases. `treenode-ctl` talks to the
server's `/admin` API on its loopback port, using a token the server keeps in
`~/.config/treenode/web-token` (mode 0600). Mappings are saved in
`~/.config/treenode/web-mounts.json` and restored after a restart; a page whose
database was removed reloads to the list.

### Running as a service behind Caddy (`/treenode_web`)

`deploy/` has a systemd unit (runs out of `/opt/treenode_tui` on
127.0.0.1:3109), a Caddy snippet (persistent 90-day `HttpOnly` cookie sessions
via `forward_auth` backed by one-time `basic_auth` on `/auth/login`, direct
`Authorization: Basic` for TUI remote sync/CLI, `/admin` not published, prefix
stripped with `X-Forwarded-Prefix`), and an installer.
`./deploy.sh` syncs the repo to `/opt/treenode_tui`, refreshes its production
`.venv`, updates `~/.local/bin/{treenode,treenode-ctl}` symlinks, and restarts
the service:

```
sudo deploy/install.sh        # first-time install: deploys to /opt/treenode_tui, Caddy login & route
./deploy.sh                   # redeploy updates from git repo -> /opt/treenode_tui and restart
./web_start.sh                # start / stop the service (uses sudo systemctl)
./web_stop.sh
./web_service.sh restart      # also: status (lists what is served), logs
treenode-ctl add ~/notes/main.db main
# → https://your-server.example.com:9443/treenode_web/main/   (…/treenode_web/ lists all)
```

## Keys (tree)

Press `F1` in any screen for its keys, or `:` for the command palette.
Keys are rebindable in `~/.config/treenode/config.json`:

```json
{ "keybindings": { "tree.delete": ["d d", "delete"] } }
```

## Layout

```
src/treenode/
  core/   store (undo log), index, ops, fields, types, tags, query, rollup, check
  db/     schema & connection          io/  importers/exporters
  ui/     app, keymap, widgets, screens/      (terminal UI)
  web/    app, cli, templates/, static/       (web UI)
```
`core` never imports `ui`; every mutation goes through `core/ops.py` so it is undoable.

Web frontend & styling: Svelte 5 (`frontend/src/`) compiled into `src/treenode/web/static/app/app.js`
(`cd frontend && npm run build`), plus DaisyUI and prebuilt Tailwind utilities in `src/treenode/web/static/app.css`.
After changing classes in `frontend/src/` or `web/templates/`, regenerate CSS with `uv run python tools/build_css.py`.

## License

MIT — see [LICENSE](LICENSE).
