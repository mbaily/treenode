"""BaseScreen: full-screen view with vim-style key dispatch, a bottom prompt
line (vim command-line style), y/N confirmations and a status bar."""

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.suggester import Suggester
from textual.widgets import Input, Label, Static

from treenode import __version__
from treenode.errors import TreenodeError
from treenode.ui.keymap import LIST_KEYS, Keymap, Match, key_token
from treenode.ui.query_complete import QueryCompletion
from treenode.ui.widgets import RowList, StatusBar

if TYPE_CHECKING:
    from treenode.ui.app import TreenodeApp

log = logging.getLogger(__name__)


class WordSuggester(Suggester):
    """Completes the last whitespace-separated word from a list."""

    def __init__(self, words: list[str]):
        super().__init__(use_cache=False, case_sensitive=False)
        self.words = words

    async def get_suggestion(self, value: str) -> str | None:
        head, _, last = value.rpartition(" ")
        if not last:
            return None
        low = last.casefold()
        for w in self.words:
            if w.casefold().startswith(low) and len(w) > len(last):
                return (head + " " if head else "") + w
        return None


class PromptBar(Horizontal):
    DEFAULT_CSS = """
    PromptBar { height: 1; display: none; background: $boost; }
    PromptBar.-active { display: block; }
    PromptBar Label { width: auto; padding: 0 1; color: $accent; text-style: bold; }
    PromptBar Input { border: none; height: 1; padding: 0; width: 1fr; background: $boost; }
    PromptBar Input:focus { border: none; }
    """

    def compose(self) -> ComposeResult:
        yield Label("", id="prompt-label")
        yield Input(id="prompt-input", select_on_focus=False)


class Title(Static):
    DEFAULT_CSS = """
    Title { dock: top; height: 1; background: $primary 40%; color: $text; text-style: bold; padding: 0 1; }
    """

    def __init__(self, text: str = "", **kwargs: Any) -> None:
        super().__init__("", **kwargs)
        self._text = text

    def on_mount(self) -> None:
        self._draw()

    def on_resize(self) -> None:
        self._draw()

    def set_text(self, text: str) -> None:
        self._text = text
        self._draw()

    def _draw(self) -> None:
        ver = f"v{__version__}"
        clean = self._text.replace("\n", " ")
        width = self.size.width - 2
        if width <= 0:
            self.update(Text(clean) + Text("  ") + Text(ver, style="dim not bold"))
            return
        if width <= len(ver) + 2:
            self.update(Text(clean))
            return
        left_w = width - len(ver) - 2
        left = Text(clean)
        if left.cell_len > left_w:
            left.truncate(left_w, overflow="ellipsis")
        pad = max(0, left_w - left.cell_len)
        self.update(left + Text(" " * (pad + 2)) + Text(ver, style="dim not bold"))


class BaseScreen(Screen[Any]):
    DEFAULT_CSS = """
    BaseScreen #bottom { dock: bottom; height: auto; }
    """
    KEYMAP: dict[str, list[str]] = LIST_KEYS
    SCREEN_NAME = "list"
    TITLE_TEXT = ""
    SUPPORTS_COUNT = True
    MAX_COUNT = 10_000

    def __init__(self) -> None:
        super().__init__()
        self._pending: list[str] = []
        self._count_buf: str = ""
        self._action_count: int | None = None
        self._prompt_future: asyncio.Future[str | None] | None = None
        self._query_completion: QueryCompletion | None = None
        self._prompt_on_change: Callable[[str], None] | None = None
        self._confirm_future: asyncio.Future[str] | None = None
        self.keymap = Keymap(self.KEYMAP)

    @property
    def has_count(self) -> bool:
        return self._action_count is not None

    def take_count(self, default: int = 1) -> int:
        return self._action_count if self._action_count is not None else default

    @property
    def tapp(self) -> "TreenodeApp":
        return self.app  # type: ignore[return-value]

    @property
    def store(self):
        return self.tapp.store

    # ---- layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Title(self.TITLE_TEXT, id="title")
        yield from self.compose_body()
        with Vertical(id="bottom"):
            yield PromptBar(id="prompt")
            yield StatusBar()

    def compose_body(self) -> ComposeResult:
        yield from ()

    def on_mount(self) -> None:
        self.keymap = Keymap.build(self.KEYMAP, self.SCREEN_NAME,
                                   self.tapp.config["keybindings"])
        lst = self.main_list()
        if lst is not None and lst.on_row_clicked is None and lst.on_row_activated is None:
            lst.on_row_activated = self._on_list_double_click
        self.update_info()

    def on_unmount(self) -> None:
        self._finish_prompt(None)
        if self._confirm_future is not None and not self._confirm_future.done():
            self._confirm_future.set_result("escape")
            self._confirm_future = None

    def _on_list_double_click(self, _index: int) -> None:
        if self.prompting or self._confirm_future is not None:
            return
        m = self.keymap.lookup(["enter"])
        if isinstance(m, Match):
            self.status.set("")
            self.run_key_action(m.action, m.arg)

    def on_external_change(self) -> None:
        """Another session changed the file: redraw from the database."""
        reload = getattr(self, "reload", None)
        if callable(reload):
            reload()
        self.update_info()

    def set_title(self, text: str) -> None:
        self.query_one("#title", Title).set_text(text)  # never markup

    @property
    def status(self) -> StatusBar:
        return self.query_one(StatusBar)

    def flash(self, message: str, error: bool = False) -> None:
        self.status.set(message, error=error)

    def update_info(self) -> None:
        self.status.set(info=self.info_text())

    def info_text(self) -> str:
        app = self.tapp
        parts = []
        if app.selection:
            parts.append(f"{len(app.selection)} selected")
        if app.store.readonly:
            parts.append("[RO]")
        badge = app.sync_badge()
        if badge:
            parts.append(badge)
        parts.append(app.store.path.name if app.store.path else "memory")
        return "  ".join(parts)

    def main_list(self) -> RowList | None:
        try:
            return self.query_one(RowList)
        except Exception:
            return None

    def focus_main(self) -> None:
        lst = self.main_list()
        if lst is not None:
            lst.focus()

    # ---- key dispatch ---------------------------------------------------------------

    @property
    def prompting(self) -> bool:
        return self._prompt_future is not None

    @property
    def text_input_active(self) -> bool:
        """True when a screen-owned Input (other than PromptBar) owns keystrokes."""
        return False

    def lookup_key(self, pending: list[str]) -> Match | str | None:
        return self.keymap.lookup(pending)

    async def on_key(self, event: events.Key) -> None:
        if self._confirm_future is not None:
            event.stop()
            event.prevent_default()
            fut, self._confirm_future = self._confirm_future, None
            if not fut.done():
                fut.set_result(key_token(event))
            return
        if self.prompting:
            if self._query_completion and event.key in ("tab", "shift+tab"):
                event.stop()
                event.prevent_default()
                inp = self.query_one("#prompt-input", Input)
                if not self._query_completion.cycle(self.store, inp, event.key == "shift+tab"):
                    self.flash("no query completions")
            elif event.key == "escape":
                event.stop()
                event.prevent_default()
                self._finish_prompt(None)
            elif event.key == "enter":
                inp = self.query_one("#prompt-input", Input)
                if self.focused is not inp:
                    event.stop()
                    event.prevent_default()
                    self._finish_prompt(inp.value)
            return
        if self.text_input_active:
            return
        tok = key_token(event)
        if tok == "escape" and (self._pending or self._count_buf):
            self._pending = []
            self._count_buf = ""
            self.status.set("")
            event.stop()
            event.prevent_default()
            return
        if self.SUPPORTS_COUNT and not self._pending:
            if tok in "123456789" or (tok == "0" and self._count_buf):
                val = min(self.MAX_COUNT, int(self._count_buf + tok))
                self._count_buf = str(val)
                self.flash(f"{self._count_buf} …")
                event.stop()
                event.prevent_default()
                return
        self._pending.append(tok)
        m = self.lookup_key(self._pending)
        if m is None and len(self._pending) > 1:
            self._pending = [tok]
            m = self.lookup_key(self._pending)
        if m is None:
            had = bool(self._count_buf)
            self._pending = []
            self._count_buf = ""
            if had:
                self.status.set("")
            return
        event.stop()
        event.prevent_default()
        if m == "prefix":
            prefix = f"{self._count_buf} " if self._count_buf else ""
            self.flash(prefix + " ".join(self._pending) + " …")
            return
        count = min(self.MAX_COUNT, int(self._count_buf)) if self._count_buf else None
        self._pending = []
        self._count_buf = ""
        assert isinstance(m, Match)
        self.status.set("")
        self._action_count = count
        try:
            self.run_key_action(m.action, m.arg)
        finally:
            self._action_count = None

    def run_key_action(self, action: str, arg: str | None = None) -> None:
        fn = getattr(self, f"do_{action}", None)
        if fn is None:
            self.flash(f"no handler for {action}", error=True)
            return
        args = (arg,) if arg is not None else ()
        self.invoke(fn, *args)

    def invoke(self, fn: Callable[..., Any], *args: Any) -> None:
        """Run a handler (sync or async) with user-error reporting. Async
        handlers run as workers so they can await prompts and screens."""
        if inspect.iscoroutinefunction(fn):
            self.run_worker(self._guard(fn, *args), exclusive=False, group="actions")
            return
        v = self.store.version
        try:
            fn(*args)
        except TreenodeError as e:
            self._user_error(e, v)
        except Exception as e:  # noqa: BLE001
            self._internal_error(e)
        self.update_info()

    def _user_error(self, e: Exception, version_before: int) -> None:
        # a failed action may have pulled in other sessions' changes (that is
        # often *why* it failed): redraw before showing the message
        if self.store.version != version_before:
            self.on_external_change()
        self.flash(str(e), error=True)

    async def _guard(self, fn: Callable[..., Any], *args: Any) -> None:
        v = self.store.version
        try:
            await fn(*args)
        except TreenodeError as e:
            self._user_error(e, v)
        except Exception as e:  # noqa: BLE001
            self._internal_error(e)
        self.update_info()

    def _internal_error(self, e: Exception) -> None:
        log.exception("internal error")
        if self.tapp.raise_errors:
            raise e
        self.flash(f"internal error: {type(e).__name__}: {e}", error=True)

    # ---- prompt line ------------------------------------------------------------

    async def ask(self, label: str, default: str = "", *,
                  on_change: Callable[[str], None] | None = None,
                  query: bool = False, suggestions: list[str] | None = None) -> str | None:
        """Prompt on the bottom line. Returns the text, or None on Escape."""
        if self._prompt_future is not None:
            self._finish_prompt(None)
        bar = self.query_one(PromptBar)
        self.query_one("#prompt-label", Label).update(Text(label))
        inp = self.query_one("#prompt-input", Input)
        self._query_completion = QueryCompletion() if query else None
        inp.suggester = WordSuggester(suggestions) if suggestions else None
        inp.value = default
        inp.cursor_position = len(default)
        self._prompt_on_change = None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str | None] = loop.create_future()
        self._prompt_future = fut
        bar.add_class("-active")
        # Prevent clicking lists/trees/grids while prompting from stealing focus
        # away from #prompt-input and breaking typing / Enter.
        suppressed = []
        for w in self.walk_children():
            if w is not inp and w.can_focus:
                w.can_focus = False
                suppressed.append(w)
        inp.focus()
        self._prompt_on_change = on_change
        try:
            return await fut
        finally:
            self._prompt_on_change = None
            self._query_completion = None
            bar.remove_class("-active")
            for w in suppressed:
                w.can_focus = True
            self.focus_main()

    def _finish_prompt(self, value: str | None) -> None:
        fut, self._prompt_future = self._prompt_future, None
        if fut is not None and not fut.done():
            fut.set_result(value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "prompt-input":
            event.stop()
            self._finish_prompt(event.value)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "prompt-input" and self._prompt_on_change and self.prompting:
            event.stop()
            try:
                self._prompt_on_change(event.value)
            except TreenodeError as e:
                self.flash(str(e), error=True)

    async def confirm(self, message: str) -> bool:
        return await self.choose_key(f"{message} [y/N]") in ("y", "Y")

    async def choose_key(self, message: str) -> str:
        """Show message on the status line and return the next key pressed
        (a key token: "y", "s", "enter", "escape", ...)."""
        if self._confirm_future is not None and not self._confirm_future.done():
            self._confirm_future.set_result("escape")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._confirm_future = fut
        self.flash(message)
        try:
            return await fut
        finally:
            if self._confirm_future is fut:
                self._confirm_future = None
            try:
                self.status.set("")
            except NoMatches:
                pass

    # ---- common list actions -------------------------------------------------------

    def do_cursor_down(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(self.take_count())

    def do_cursor_up(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(-self.take_count())

    def do_top(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_cursor(self.take_count() - 1 if self.has_count else 0)

    def do_bottom(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_cursor(self.take_count() - 1 if self.has_count else lst.row_count() - 1)

    def do_half_page_down(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(max(1, lst.page_height // 2) * self.take_count())

    def do_half_page_up(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(-max(1, lst.page_height // 2) * self.take_count())

    def do_page_down(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(lst.page_height * self.take_count())

    def do_page_up(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_by(-lst.page_height * self.take_count())

    def do_center_cursor(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.center_cursor()

    def do_cursor_to_top(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.cursor_to_top()

    def do_cursor_to_bottom(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.cursor_to_bottom()

    def do_scroll_down(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.scroll_viewport(self.take_count())

    def do_scroll_up(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.scroll_viewport(-self.take_count())

    def do_viewport_top(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_to_viewport_top(self.take_count(1) - 1)

    def do_viewport_bottom(self) -> None:
        if (lst := self.main_list()) is not None:
            lst.move_to_viewport_bottom(self.take_count(1) - 1)

    def do_back(self) -> None:
        self.dismiss(None)

    def do_help(self) -> None:
        from treenode.ui.screens.lists import HelpScreen
        self.app.push_screen(HelpScreen(self))
