#!/usr/bin/env python3
"""Generate crisp PNG PWA icons from the treenode SVG mark using headless Chromium."""

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "src" / "treenode" / "web" / "static" / "icons"

SVG_MARK = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#ffa62b" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:100%;height:100%;display:block">
  <rect x="3" y="3" width="6" height="6" rx="1"/>
  <rect x="15" y="3" width="6" height="6" rx="1"/>
  <rect x="15" y="15" width="6" height="6" rx="1"/>
  <path d="M9 6h6M6 9v9h9"/>
</svg>"""

SPECS = [
    ("icon-192.png", 192, 0.16),
    ("icon-512.png", 512, 0.16),
    ("icon-512-maskable.png", 512, 0.24),
    ("apple-touch-icon.png", 180, 0.16),
]


def main() -> int:
    from playwright.sync_api import sync_playwright

    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
    if chrome is None:
        sys.exit("needs Chrome or Chromium")
    ICONS.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        for fname, size, pad in SPECS:
            page = browser.new_page(viewport={"width": size, "height": size}, device_scale_factor=1)
            inset = int(round(size * pad))
            html = (
                "<!doctype html><html><head><style>"
                "html,body{margin:0;padding:0;width:100%;height:100%;background:#000;"
                "display:flex;align-items:center;justify-content:center;}"
                f".wrap{{width:{size - 2 * inset}px;height:{size - 2 * inset}px;}}"
                "</style></head><body>"
                f'<div class="wrap">{SVG_MARK}</div>'
                "</body></html>"
            )
            page.set_content(html)
            out = ICONS / fname
            page.screenshot(path=str(out), type="png")
            page.close()
            print(f"wrote {out} ({out.stat().st_size} bytes)")
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
