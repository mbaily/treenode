"""Choose a database from a treenode-web server before opening a local replica."""

from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from treenode.core.remote_sync import RemoteMount
from treenode.ui.app import BLACK_THEME


class RemotePicker(App[str | None]):
    TITLE = "Clone a remote database"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [("escape", "quit", "Cancel")]
    CSS = """
    Screen { background: $background; padding: 1 2; }
    OptionList { height: 1fr; }
    """

    def __init__(self, mounts: list[RemoteMount]):
        super().__init__()
        self.mounts = mounts
        self.register_theme(BLACK_THEME)
        self.theme = BLACK_THEME.name

    def compose(self) -> ComposeResult:
        yield Static("Choose a database to clone")
        yield OptionList(*(
            Option(Text(mount.name + ("  [read-only]" if mount.readonly else "")), id=mount.name)
            for mount in self.mounts
        ))
        yield Static("↑/↓: move   Enter: clone   Esc: cancel")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.exit(event.option.id)
