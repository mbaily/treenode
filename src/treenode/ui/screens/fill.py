"""Fill series with a preview (`g +`): shows what fill would add and lets you
change it first: step the value, jump to today, add up to today (catch up),
add several in a row, or edit the name. Mirrors the web app's Fill… dialog
(frontend/src/components/FillSeriesDialog.svelte)."""

from datetime import date

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.widgets import Input

from treenode.core.series import MAX_FILL, can_jump_to_today, series_names, series_up_to_today
from treenode.ui.base import BaseScreen
from treenode.ui.widgets import RowList

HELP = ("↑/↓ step  ·  pgup/pgdn ×N  ·  ctrl+t today  ·  ctrl+o up to today  ·  "
        "ctrl+n next  ·  ctrl+r carry  ·  enter add  ·  esc cancel")


class FillScreen(BaseScreen):
    """Dismisses with `(names, carry_mode)` where `carry_mode` is None | 'move' | 'copy', or None."""

    DEFAULT_CSS = """
    FillScreen #fill-name { height: 3; }
    """

    def __init__(
        self,
        names: list[str],
        today: date | None = None,
        carry_items: list[tuple[int, int, str]] | None = None,
        carry_move_items: list[tuple[int, int, str]] | None = None,
        carry_copy_items: list[tuple[int, int, str]] | None = None,
    ):
        super().__init__()
        self.names = names
        t = today or date.today()
        self.today = (t.year, t.month, t.day)
        self.has_today = can_jump_to_today(names)
        self.up_to = series_up_to_today(names, self.today) if self.has_today else []
        fallback = list(carry_items or [])
        self.carry_move_items = list(carry_move_items) if carry_move_items is not None else fallback
        self.carry_copy_items = list(carry_copy_items) if carry_copy_items is not None else fallback
        self.carry_mode: str | None = None  # None | "move" | "copy" (move first on ctrl+r)
        self.mode = "next"      # next | today | upto
        self.steps = 1
        self.count = 1
        self.edited: str | None = None
        self._shown = ""        # the value we put in the input (its Changed is not an edit)

    def compose_body(self) -> ComposeResult:
        yield Input(id="fill-name")
        lst = RowList(id="fill-preview", empty_text="(nothing to add)")
        lst.can_focus = False
        yield lst

    def on_mount(self) -> None:
        super().on_mount()
        self.refresh_view()
        self.query_one("#fill-name", Input).focus()

    @property
    def text_input_active(self) -> bool:
        return True

    def focus_main(self) -> None:
        self.query_one("#fill-name", Input).focus()

    # ---- state ------------------------------------------------------------------

    def proposal(self) -> list[str] | None:
        if self.mode == "upto":
            return self.up_to
        return series_names(self.names, self.steps, self.count,
                            self.today if self.mode == "today" else None)

    def to_add(self) -> list[str]:
        if self.edited is not None:
            return [self.edited] if self.edited.strip() else []
        return self.proposal() or []

    def set_mode(self, mode: str) -> None:
        if mode == "today" and not self.has_today:
            self.flash("no date, week, month, quarter or weekday in the name")
            return
        if mode == "upto" and not self.up_to:
            self.flash("no date in the name" if not self.has_today else "already up to today")
            return
        self.mode = mode
        self.edited = None
        self.steps = 0 if mode == "today" else 1
        if mode == "upto":
            self.count = 1
        self.refresh_view()

    def step(self, d: int) -> None:
        if self.mode == "upto":
            self.mode, self.steps = "next", 1
        self.edited = None
        self.steps = max(1, self.steps + d) if self.mode == "next" else self.steps + d
        self.refresh_view()

    def set_count(self, d: int) -> None:
        if self.mode == "upto" or self.edited is not None:
            return
        self.count = min(MAX_FILL, max(1, self.count + d))
        self.refresh_view()

    @property
    def active_carry_items(self) -> list[tuple[int, int, str]]:
        return self.carry_copy_items if self.carry_mode == "copy" else self.carry_move_items

    def toggle_carry(self) -> None:
        if not self.carry_move_items and not self.carry_copy_items:
            self.flash("no uncompleted children to carry over")
            return
        self.carry_mode = {None: "move", "move": "copy", "copy": None}[self.carry_mode]
        self.refresh_view()

    def refresh_view(self) -> None:
        names = self.to_add()
        if self.edited is None:
            inp = self.query_one("#fill-name", Input)
            self._shown = names[0] if names else ""
            inp.value = self._shown
            inp.cursor_position = len(inp.value)
        mode = {"next": "next", "today": "from today", "upto": "up to today"}[self.mode]
        if self.edited is not None:
            mode = "typed name"
        count = f"  ×{self.count}" if self.mode != "upto" and self.edited is None else ""
        items = self.active_carry_items
        carry_badge = f"  carry: {len(items)} ({self.carry_mode})" if self.carry_mode else ""
        self.set_title(f"Fill after {self.names[-1]}   [{mode}{count}{carry_badge}]   {HELP}")
        rows = [Text(n) for n in names]
        if names and self.carry_mode and items:
            for _, depth, cname in items:
                rows.append(Text("  " * (depth + 1) + "↳ " + cname, style="cyan"))
        if not names:
            rows = [Text("no value for that (out of range)" if self.proposal() is None
                         else "nothing to add", style="yellow")]
        self.query_one("#fill-preview", RowList).set_rows(rows, cursor=0)
        if names:
            base_msg = f"adds {len(names)} node(s) below '{self.names[-1]}'"
            if self.carry_mode == "move" and items:
                base_msg += f" + {len(items)} moved (ctrl+r: copy)"
            elif self.carry_mode == "copy" and items:
                base_msg += f" + {len(items)} copied (ctrl+r: off)"
            elif self.carry_move_items:
                base_msg += f"  (ctrl+r: move {len(self.carry_move_items)} uncompleted)"
            self.flash(base_msg)
        else:
            self.flash("")

    # ---- events -----------------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "fill-name":
            super().on_input_changed(event)
            return
        event.stop()
        # Changed arrives after the fact, also for values we set ourselves
        if self.edited is None and event.value == self._shown:
            return
        self.edited = event.value
        self.refresh_view()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "fill-name":
            super().on_input_submitted(event)
            return
        event.stop()
        self.submit()

    def submit(self) -> None:
        names = self.to_add()
        if names:
            self.dismiss((names, self.carry_mode))

    async def on_key(self, event: events.Key) -> None:
        if self.prompting or self._confirm_future is not None:
            return
        handled = True
        match event.key:
            case "up":
                self.step(1)
            case "down":
                self.step(-1)
            case "pageup":
                self.set_count(1)
            case "pagedown":
                self.set_count(-1)
            case "ctrl+t":
                self.set_mode("today")
            case "ctrl+o":
                self.set_mode("upto")
            case "ctrl+n":
                self.set_mode("next")
            case "ctrl+r":
                self.toggle_carry()
            case "escape":
                self.dismiss(None)
            case _:
                handled = False
        if handled:
            event.stop()
            event.prevent_default()
