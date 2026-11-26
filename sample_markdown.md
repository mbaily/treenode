# Markdown Viewer Showcase

Welcome to **treenode's** Markdown viewer! This sample document exercises headings, lists, tables, code blocks, links, blockquotes, and scrolling so you can try out both the TUI viewer (`v`) and the web UI preview.

Jump straight to [Tables](#tables), [Code Blocks](#code-blocks), or [Viewer Keybindings](#viewer-keybindings).

---

## Text Formatting & Tags

You can mix *italic*, **bold**, ***bold italic***, ~~strikethrough~~, and `inline code`.

Notice that `# Heading` (with a space) stays a heading, while `#markdown` and `#demo/sample` (no space) are automatically picked up as node tags.

> **Tip:** Press `t` in the TUI viewer to toggle the Table of Contents sidebar, or press `E` to jump right back into Vim and live-reload on `:wq`.

---

## Lists

### Bullet & Nested Lists

- Outliner features
  - Hierarchical tree with Vim navigation
  - Typed fields & descendant rollups
  - Simultaneous TUI + web editing on the same SQLite DB
- Markdown viewer features
  - Rendered via Textual's `MarkdownViewer`
  - Safe server-side rendering in `treenode-web`

### Numbered Steps

1. Highlight any node in the tree and press `E` to edit notes in Vim.
2. Run `:r sample_markdown.md` and save with `:wq`.
3. Press `v` to open the rendered Markdown viewer.
4. Press `t` to inspect the Table of Contents.

### Checklist

- [x] Reuse existing `notes` column (no DB migration)
- [x] Full-screen `MarkdownViewer` with Vim scrolling
- [x] Live-reload after editing in `$EDITOR`
- [x] Render Markdown in `treenode-web` with Preview/Edit toggle
- [ ] Add your own notes here

---

## Tables

| Key | Screen | Action |
| --- | --- | --- |
| `v` | Tree / Details | Open Markdown viewer |
| `E` | Tree / Details / Viewer | Edit in `$EDITOR` (Vim) |
| `t` | Viewer | Toggle Table of Contents |
| `j` / `k` | Viewer | Scroll down / up |
| `Ctrl+d` / `Ctrl+u` | Viewer | Half-page down / up |
| `g g` / `G` | Viewer | Jump to top / bottom |
| `u` / `Ctrl+r` | Viewer | Undo / redo and live-reload |
| `q` / `Esc` | Viewer | Return to previous screen |

---

## Code Blocks

### Python

```python
from treenode.core import ops
from treenode.core.store import Store

with Store.open("treenode.db") as store:
    nid = ops.create_node(store, "Release Notes #release")
    ops.set_notes(store, nid, "# v0.2\n\n- Added Markdown viewer!")
```

### Shell

```bash
# Run the TUI
./run.sh

# Run the web UI alongside it
./run_web.sh
```

---

## Links & References

- External link (opens in browser): [Textual Documentation](https://textual.textualize.io)
- Internal heading link: [Back to top](#markdown-viewer-showcase)

---

## Viewer Keybindings

This final section gives the document a bit of extra vertical height so you can test `Ctrl+d`, `Ctrl+u`, `g g`, and `G` scrolling cleanly.

1. Press `g g` to snap back to the top.
2. Press `G` to jump right back down here.
3. Press `E`, tweak a heading, save & quit Vim, and watch the viewer and TOC refresh immediately.
4. Press `u` inside the viewer to undo that edit and watch it revert live.
