"""System clipboard via external tools (SPEC §11.2).

Writing also happens through Textual's OSC 52 support in the UI, which works
over SSH; these helpers add native clipboard tools when available and are the
only way to *read* the clipboard."""

import os
import shutil
import subprocess

from treenode.errors import TreenodeError

TIMEOUT = 3.0


class ClipboardError(TreenodeError):
    pass


def _candidates(read: bool) -> list[list[str]]:
    wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    wl = [["wl-paste", "--no-newline"]] if read else [["wl-copy"]]
    x = ([["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]]
         if read else
         [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]])
    mac = [["pbpaste"]] if read else [["pbcopy"]]
    order = wl + x if wayland else x + wl
    return [c for c in order + mac if shutil.which(c[0])]


def copy(text: str) -> bool:
    """Copy to the system clipboard. Returns False if no tool is available."""
    for cmd in _candidates(read=False):
        try:
            subprocess.run(cmd, input=text, text=True, check=True, timeout=TIMEOUT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except (subprocess.SubprocessError, OSError):
            continue
    return False


def paste() -> str:
    """Read the system clipboard. Raises ClipboardError if impossible."""
    cmds = _candidates(read=True)
    if not cmds:
        raise ClipboardError("no clipboard tool found (install wl-clipboard, xclip or xsel)")
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=TIMEOUT)
            return r.stdout
        except (subprocess.SubprocessError, OSError):
            continue
    raise ClipboardError("could not read the clipboard")
