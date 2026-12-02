"""Screen for adding a link between two nodes selected in the tree."""

from dataclasses import dataclass

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Checkbox, Input, Label, Static

from treenode.ui.base import BaseScreen


@dataclass(frozen=True, slots=True)
class LinkNode:
    node_id: int
    name: str
    path: str


class NodeLinkScreen(BaseScreen):
    TITLE_TEXT = "Add node link"
    SCREEN_NAME = "node_link"
    KEYMAP = {}
    SUPPORTS_COUNT = False

    DEFAULT_CSS = """
    NodeLinkScreen #link-form { background: $surface; }
    NodeLinkScreen .link-row { height: auto; }
    NodeLinkScreen .link-label { width: 16; text-style: bold; }
    NodeLinkScreen .link-value { width: 1fr; }
    NodeLinkScreen #link-name-row, NodeLinkScreen #link-source-row { margin-bottom: 1; }
    NodeLinkScreen #link-field-name {
        width: 1fr; height: 1; padding: 0; border: none; background: $boost;
    }
    NodeLinkScreen #link-field-name:focus { border: none; background: $accent 30%; }
    NodeLinkScreen #link-direction { height: auto; }
    NodeLinkScreen #link-direction:focus { background: $accent 45%; }
    NodeLinkScreen #link-bidirectional { margin-top: 1; }
    NodeLinkScreen #link-hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [
        Binding("s", "swap", show=False),
        Binding("p", "toggle_paths", show=False),
        Binding("b", "toggle_bidirectional", show=False),
        Binding("enter", "accept", show=False, priority=True),
        Binding("escape", "cancel", show=False),
    ]

    def __init__(self, source: LinkNode, target: LinkNode) -> None:
        super().__init__()
        self.source = source
        self.target = target
        self.show_paths = False

    def compose_body(self) -> ComposeResult:
        with VerticalScroll(id="link-form", can_focus=False):
            with Horizontal(id="link-name-row", classes="link-row"):
                yield Label("Link field name", classes="link-label")
                yield Input(id="link-field-name", select_on_focus=False)
            direction = Vertical(id="link-direction")
            direction.can_focus = True
            with direction:
                with Horizontal(id="link-source-row", classes="link-row"):
                    yield Label("Add field to", classes="link-label")
                    yield Static(id="link-source", classes="link-value", markup=False)
                with Horizontal(classes="link-row"):
                    yield Label("Link to", classes="link-label")
                    yield Static(id="link-target", classes="link-value", markup=False)
            yield Checkbox("Bidirectional", id="link-bidirectional", compact=True)
            yield Static(id="link-hint")

    def on_mount(self) -> None:
        super().on_mount()
        self.show_direction()
        self.query_one("#link-field-name", Input).focus()

    def show_direction(self) -> None:
        if self.show_paths:
            source, target = self.source.path, self.target.path
            path_hint = "p show names"
        else:
            source, target = self.source.name, self.target.name
            path_hint = "p show paths"
        self.query_one("#link-source", Static).update(source)
        self.query_one("#link-target", Static).update(target)
        self.query_one("#link-hint", Static).update(
            f"Tab focus options · s swap nodes · {path_hint} · b bidirectional · Enter add · Esc cancel"
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "swap":
            return self.focused is not None and self.focused.id == "link-direction"
        if action in ("toggle_paths", "toggle_bidirectional"):
            return self.focused is not None and not isinstance(self.focused, Input)
        return super().check_action(action, parameters)

    def action_swap(self) -> None:
        self.source, self.target = self.target, self.source
        self.show_direction()

    def action_toggle_paths(self) -> None:
        self.show_paths = not self.show_paths
        self.show_direction()

    def action_toggle_bidirectional(self) -> None:
        self.query_one("#link-bidirectional", Checkbox).toggle()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "link-field-name":
            self.flash("")

    def action_accept(self) -> None:
        field = self.query_one("#link-field-name", Input)
        name = field.value.strip()
        if not name:
            self.flash("Enter a link field name.", error=True)
            field.focus()
            return
        bidirectional = self.query_one("#link-bidirectional", Checkbox).value
        self.dismiss((name, self.source.node_id, self.target.node_id, bidirectional))

    def action_cancel(self) -> None:
        self.dismiss(None)
