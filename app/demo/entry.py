"""GET /demo serves the app shell and tells crawlers not to index it."""

from __future__ import annotations

from pathlib import Path

from fastapi.responses import HTMLResponse

_ROBOTS = '<meta name="robots" content="noindex, nofollow">'
_HEADERS = {"X-Robots-Tag": "noindex, nofollow"}
_MISSING = (
    "<!doctype html><head>"
    f"{_ROBOTS}"
    "</head><body>Demo entry is unavailable.</body>"
)


def render_demo_entry(index: Path) -> HTMLResponse:
    if not index.is_file():
        return HTMLResponse(_MISSING, status_code=404, headers=_HEADERS)
    html = index.read_text(encoding="utf-8")
    if 'name="robots"' not in html:
        if "</head>" in html:
            html = html.replace("</head>", f"{_ROBOTS}</head>", 1)
        else:
            html = f"{_ROBOTS}{html}"
    return HTMLResponse(html, headers=_HEADERS)
