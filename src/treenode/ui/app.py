"""The Textual application: shared UI state and services for the screens."""

import os
import shlex
import subprocess
import tempfile
import threading
import webbrowser
from collections.abc import Callable

from textual.app import App
from textual.theme import Theme

from treenode import clipboard
from treenode.config import Config
from treenode.core.remote_sync import (
    SyncAuthError,
    SyncError,
    SyncOfflineError,
    SyncReadOnlyError,
    SyncResult,
    Transport,
    sync_once,
)
from treenode.core.store import Store
from treenode.errors import ValidationError
from treenode.ui.selection import OrderedIdSet


# The only theme: dark, on a pure black background.
BLACK_THEME = Theme(
    name="treenode-black",
    primary="#0178D4",
    secondary="#3a6ea5",
    accent="#ffa62b",
    warning="#ffa62b",
    error="#e0445f",
    success="#4EBF71",
    foreground="#e0e0e0",
    background="#000000",
    surface="#000000",
    panel="#161616",
    boost="#1c1c1c",
    dark=True,
)


class TreenodeApp(App[None]):
    TITLE = "treenode"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: #000000; }
    """

    def __init__(self, store: Store, config: Config, *,
                 editor_hook: Callable[[str], str | None] | None = None,
                 raise_errors: bool = False,
                 sync_transport: Transport | None = None,
                 sync_auth: tuple[str, str] | None = None,
                 sync_ca_cert: str | None = None):
        super().__init__()
        self.store = store
        self.config = config
        self.planner_profile_id = 1
        self.selection = OrderedIdSet()  # remembers the order nodes were selected in
        self.register: tuple[str, list[int]] | None = None
        self.last_search: tuple[str, bool] | None = None
        self.jumps: list[int] = []
        self.jump_pos = 0
        self.editor_hook = editor_hook
        self.raise_errors = raise_errors
        self.sync_transport = sync_transport
        self.sync_auth = sync_auth
        sync_cfg = config.data.get("sync") or {}
        self.auto_sync: bool = bool(sync_cfg.get("auto", True))
        self.sync_interval: float = max(1.0, float(sync_cfg.get("interval", 5) or 5))
        self.sync_ca_cert: str | None = sync_ca_cert or sync_cfg.get("ca_cert") or None
        self.sync_state: str = "synced" if store.is_replica else ""
        self.sync_error: str | None = None
        self._sync_lock = threading.Lock()
        self._sync_running = False
        self._sync_again = False
        self._queued_full = self._queued_manual = False
        self._last_pushed_version = store.version
        self.url_opener: Callable[[str], None] = lambda url: threading.Thread(
            target=webbrowser.open, args=(url,), daemon=True).start()
        self.register_theme(BLACK_THEME)
        self.theme = BLACK_THEME.name

    SYNC_INTERVAL = 1.0  # seconds between checks for edits by other sessions

    def on_mount(self) -> None:
        from treenode.ui.screens.tree import TreeScreen
        self.push_screen(TreeScreen())
        self.set_interval(self.SYNC_INTERVAL, self.check_external_changes)
        if self.store.is_replica and not self.store.readonly:
            self.set_interval(self.sync_interval, self._auto_sync_tick)
            if self.auto_sync:
                self.set_timer(0.3, self._auto_sync_tick)
        for w in self.config.warnings:
            self.notify(w, severity="warning", timeout=8, markup=False)

    def check_external_changes(self) -> bool:
        """Pick up edits made by other processes (another TUI, the web app)
        and refresh the visible screen."""
        changed = self.store.sync()
        if changed:
            scr = self.screen
            refresh = getattr(scr, "on_external_change", None)
            if refresh is not None:
                refresh()
        if (
            self.store.is_replica
            and not self.store.readonly
            and self.auto_sync
            and self.store.version != self._last_pushed_version
            and self.store.outbox_count() > 0
        ):
            self._last_pushed_version = self.store.version
            self.trigger_sync(manual=False)
        return changed

    # ---- remote sync -----------------------------------------------------------

    def sync_badge(self) -> str:
        """Compact status bar indicator for remote replicas (empty for standalone DBs)."""
        if not self.store.is_replica:
            return ""
        pending = self.store.outbox_count()
        conflicts = self.store.conflict_count()
        parts: list[str] = []
        if self.sync_state == "syncing":
            parts.append("syncing…")
        elif self.sync_state == "offline":
            parts.append("offline")
        elif self.sync_state == "error":
            parts.append("sync err")
        elif pending == 0:
            parts.append("synced" if self.auto_sync else "synced·manual")
        if self.store.remote_readonly:
            parts.append("remote read-only")
        if pending > 0:
            parts.append(f"{pending} pending")
        if conflicts > 0:
            parts.append(f"!{conflicts} conflict" + ("" if conflicts == 1 else "s"))
        return "[" + " · ".join(parts) + "]" if parts else ""

    def _auto_sync_tick(self) -> None:
        if not self.auto_sync or not self.store.is_replica or self.store.readonly:
            return
        self.trigger_sync(manual=False)

    def trigger_sync(self, *, force_full: bool = False, manual: bool = False) -> None:
        """Start a remote sync pass (off the UI thread when file-backed)."""
        if not self.store.is_replica:
            if manual:
                raise ValidationError("not a remote replica (use `treenode clone` to create one)")
            return
        if self.store.readonly:
            if manual:
                raise ValidationError("cannot sync while open --readonly")
            return
        db_path = self.store.path
        if db_path is not None:
            with self._sync_lock:
                if self._sync_running:
                    self._sync_again = True
                    self._queued_full |= force_full
                    self._queued_manual |= manual
                    return
                self._sync_running = True

        if manual:
            self.sync_state = "syncing"
            self._refresh_status_bar()

        username, password = self.sync_auth or (None, None)
        if db_path is None:
            # In-memory store (tests): run directly on current thread
            try:
                res = sync_once(
                    self.store,
                    username=username,
                    password=password,
                    ca_cert=self.sync_ca_cert,
                    force_full=force_full,
                    transport=self.sync_transport,
                )
                self._on_sync_finished(res, None, manual)
            except Exception as e:
                self._on_sync_finished(None, e, manual)
            return

        undo_depth = self.store.undo_depth
        transport = self.sync_transport
        ca_cert = self.sync_ca_cert

        def _worker() -> None:
            res: SyncResult | None = None
            err: Exception | None = None
            wstore: Store | None = None
            try:
                wstore = Store.open(db_path, readonly=False, undo_depth=undo_depth)
                res = sync_once(
                    wstore, username=username, password=password, ca_cert=ca_cert,
                    force_full=force_full, transport=transport,
                )
            except Exception as e:
                err = e
            finally:
                if wstore is not None:
                    try:
                        wstore.close()
                    except Exception:
                        pass
            try:
                self.call_from_thread(self._on_sync_finished, res, err, manual)
            except Exception:
                with self._sync_lock:
                    self._sync_running = False

        threading.Thread(target=_worker, name="treenode-sync", daemon=True).start()

    def _refresh_status_bar(self) -> None:
        try:
            update = getattr(self.screen, "update_info", None)
            if callable(update):
                update()
        except Exception:
            pass

    def _on_sync_finished(self, res: SyncResult | None, err: Exception | None, manual: bool) -> None:
        rerun = False
        with self._sync_lock:
            self._sync_running = False
            rerun = self._sync_again
            self._sync_again = False
            queued_full, queued_manual = self._queued_full, self._queued_manual
            self._queued_full = self._queued_manual = False

        if err is not None:
            if isinstance(err, SyncReadOnlyError):
                self.sync_state = "readonly"
                self.sync_error = str(err)
            elif isinstance(err, SyncOfflineError):
                self.sync_state = "offline"
                self.sync_error = str(err)
            else:
                self.sync_state = "error"
                self.sync_error = str(err)
            self._refresh_status_bar()
            if manual or isinstance(err, SyncAuthError):
                flash = getattr(self.screen, "flash", None)
                if callable(flash):
                    flash(str(err), error=True)
            if queued_manual or queued_full:
                self.trigger_sync(force_full=queued_full, manual=queued_manual)
            return

        assert res is not None
        self.sync_state = "synced"
        self.sync_error = None
        pulled_external = self.store.sync()
        self._last_pushed_version = self.store.version

        scr = self.screen
        if res.remapped.get("node"):
            tree_screen = self.tree_screen
            if scr is not tree_screen:
                tree_screen.refresh_tree()
        if pulled_external or res.changed:
            keep = getattr(getattr(scr, "tree", None), "cursor_id", None)
            refresh_tree = getattr(scr, "refresh_tree", None)
            if callable(refresh_tree):
                refresh_tree(keep=keep)
            else:
                reload_fn = getattr(scr, "reload", None)
                if callable(reload_fn):
                    reload_fn()
                else:
                    on_ext = getattr(scr, "on_external_change", None)
                    if callable(on_ext):
                        on_ext()
        self._refresh_status_bar()

        flash = getattr(scr, "flash", None)
        if callable(flash):
            if res.conflicts:
                n = len(res.conflicts)
                flash(
                    f"sync: {n} conflict{'s' if n != 1 else ''} logged (:conflicts to view)",
                    error=True,
                )
            elif manual and res.readonly and res.pending:
                flash("remote read-only — pending edits kept locally")
            elif manual:
                parts: list[str] = []
                if res.pushed:
                    parts.append(f"pushed {res.pushed}")
                if res.pulled_full:
                    parts.append("pulled full")
                elif res.pulled_changes:
                    parts.append(f"pulled {res.pulled_changes}")
                summary = ", ".join(parts) if parts else "up to date"
                flash(f"synced: {summary} (seq {res.seq})")

        if rerun or (self.auto_sync and res.pending > 0 and not res.readonly):
            self.trigger_sync(force_full=queued_full, manual=queued_manual)

    # ---- navigation ------------------------------------------------------------

    @property
    def tree_screen(self):
        from treenode.ui.screens.tree import TreeScreen
        for s in self.screen_stack:
            if isinstance(s, TreeScreen):
                return s
        raise RuntimeError("no tree screen")

    def pop_to_tree(self) -> None:
        """Return to the root TreeScreen without changing cursor/filter."""
        from treenode.ui.screens.tree import TreeScreen
        while not isinstance(self.screen, TreeScreen) and len(self.screen_stack) > 1:
            self.pop_screen()

    def goto_node(self, node_id: int) -> None:
        """Return to the tree screen and put the cursor on node_id."""
        self.pop_to_tree()
        scr = self.tree_screen
        scr.refresh_tree()
        scr.goto(node_id)

    def record_jump(self, node_id: int) -> None:
        del self.jumps[self.jump_pos:]
        if not self.jumps or self.jumps[-1] != node_id:
            self.jumps.append(node_id)
        self.jumps = self.jumps[-100:]
        self.jump_pos = len(self.jumps)

    def jump_back(self, current: int | None) -> int | None:
        live = self.store.index.is_live
        if self.jump_pos == len(self.jumps) and current is not None:
            if not self.jumps or self.jumps[-1] != current:
                self.jumps.append(current)
            self.jump_pos = len(self.jumps) - 1
        while self.jump_pos > 0:
            self.jump_pos -= 1
            if live(self.jumps[self.jump_pos]) and self.jumps[self.jump_pos] != current:
                return self.jumps[self.jump_pos]
        return None

    def jump_forward(self) -> int | None:
        live = self.store.index.is_live
        while self.jump_pos < len(self.jumps) - 1:
            self.jump_pos += 1
            if live(self.jumps[self.jump_pos]):
                return self.jumps[self.jump_pos]
        return None

    # ---- external services --------------------------------------------------------

    async def edit_text(self, text: str, suffix: str = ".md") -> str | None:
        """Edit text in $EDITOR (suspending the TUI). Returns None if the
        editor failed."""
        if self.editor_hook is not None:
            return self.editor_hook(text)
        fd, path = tempfile.mkstemp(prefix="treenode-", suffix=suffix)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            try:
                parts = shlex.split(self.config.editor)
                if not parts:
                    raise ValueError("empty editor command")
                cmd = [*parts, path]
                with self.suspend():
                    rc = subprocess.call(cmd)
            except Exception as e:  # SuspendNotSupported, FileNotFoundError, ValueError...
                raise ValidationError(f"could not run editor {self.config.editor!r}: {e}") from e
            if rc != 0:
                raise ValidationError(f"editor exited with status {rc}; changes discarded")
            with open(path, encoding="utf-8") as f:
                new = f.read()
            if text.endswith("\n") or not new.endswith("\n"):
                return new
            return new[:-1]  # editors add a trailing newline
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def copy_to_system(self, text: str) -> None:
        self.copy_to_clipboard(text)  # OSC 52 (works over SSH)
        clipboard.copy(text)

    def open_url(self, url: str) -> None:
        self.url_opener(url)
