"""Dialog for adding a link between two nodes selected in the tree."""

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, Static


class NodeLinkDialog(ModalScreen[tuple[str, int, int] | None]):
    CSS = """
    NodeLinkDialog { align: center middle; background: $background 65%; }
    NodeLinkDialog #link-dialog {
        width: 90%; max-width: 76; height: auto; max-height: 100%;
        padding: 1 2; border: round $primary; background: $surface;
        overflow-y: auto;
    }
    NodeLinkDialog #link-title { text-style: bold; margin-bottom: 1; }
    NodeLinkDialog #link-direction { padding: 0 1; }
    NodeLinkDialog #link-direction:focus { background: $primary 40%; }
    NodeLinkDialog #link-hint { color: $text-muted; margin-top: 1; }
    NodeLinkDialog #link-error { color: $error; }
    """
    BINDINGS = [
        Binding("s", "swap", show=False),
        Binding("enter", "accept", show=False, priority=True),
        Binding("escape", "cancel", show=False),
    ]

    def __init__(self, source: tuple[int, str], target: tuple[int, str]) -> None:
        super().__init__()
        self.source = source
        self.target = target

    def compose(self) -> ComposeResult:
        with Vertical(id="link-dialog"):
            yield Label("Add node link", id="link-title")
            yield Label("Link field name")
            yield Input(id="link-field-name", select_on_focus=False)
            direction = Static(id="link-direction", markup=False)
            direction.can_focus = True
            yield direction
            yield Static("Tab change focus · s swap nodes · Enter add · Esc cancel", id="link-hint")
            yield Static(id="link-error")

    def on_mount(self) -> None:
        self.show_direction()
        self.query_one("#link-field-name", Input).focus()

    def show_direction(self) -> None:
        source_id, source_path = self.source
        target_id, target_path = self.target
        self.query_one("#link-direction", Static).update(
            f"Add field to {source_path} (#{source_id})\nLink to {target_path} (#{target_id})"
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "swap":
            return self.focused is not None and self.focused.id == "link-direction"
        return super().check_action(action, parameters)

    def action_swap(self) -> None:
        self.source, self.target = self.target, self.source
        self.show_direction()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.query_one("#link-error", Static).update("")

    def action_accept(self) -> None:
        field = self.query_one("#link-field-name", Input)
        name = field.value.strip()
        if not name:
            self.query_one("#link-error", Static).update("Enter a link field name.")
            field.focus()
            return
        self.dismiss((name, self.source[0], self.target[0]))

    def action_cancel(self) -> None:
        self.dismiss(None)
