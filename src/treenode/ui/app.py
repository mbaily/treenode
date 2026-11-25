"""The Textual application: shared UI state and services for the screens."""

import os
import shlex
import subprocess
import tempfile
import threading
import webbrowser
from collections.abc import Callable

from textual.app import App

from treenode import clipboard
from treenode.config import Config
from treenode.core.store import Store
from treenode.errors import ValidationError


class TreenodeApp(App[None]):
    TITLE = "treenode"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    Screen { background: $surface; }
    """

    def __init__(self, store: Store, config: Config, *,
                 editor_hook: Callable[[str], str | None] | None = None,
                 raise_errors: bool = False):
        super().__init__()
        self.store = store
        self.config = config
        self.selection: set[int] = set()
        self.register: tuple[str, list[int]] | None = None
        self.last_search: tuple[str, bool] | None = None
        self.jumps: list[int] = []
        self.jump_pos = 0
        self.editor_hook = editor_hook
        self.raise_errors = raise_errors
        self.url_opener: Callable[[str], None] = lambda url: threading.Thread(
            target=webbrowser.open, args=(url,), daemon=True).start()
        theme = config["theme"]
        if theme in self.available_themes:
            self.theme = theme
        else:
            config.warnings.append(f"unknown theme {theme!r}")

    def on_mount(self) -> None:
        from treenode.ui.screens.tree import TreeScreen
        self.push_screen(TreeScreen())
        for w in self.config.warnings:
            self.notify(w, severity="warning", timeout=8, markup=False)

    # ---- navigation ------------------------------------------------------------

    @property
    def tree_screen(self):
        from treenode.ui.screens.tree import TreeScreen
        for s in self.screen_stack:
            if isinstance(s, TreeScreen):
                return s
        raise RuntimeError("no tree screen")

    def goto_node(self, node_id: int) -> None:
        """Return to the tree screen and put the cursor on node_id."""
        from treenode.ui.screens.tree import TreeScreen
        while not isinstance(self.screen, TreeScreen) and len(self.screen_stack) > 1:
            self.pop_screen()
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
            cmd = [*shlex.split(self.config.editor), path]
            try:
                with self.suspend():
                    rc = subprocess.call(cmd)
            except Exception as e:  # SuspendNotSupported, FileNotFoundError...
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
